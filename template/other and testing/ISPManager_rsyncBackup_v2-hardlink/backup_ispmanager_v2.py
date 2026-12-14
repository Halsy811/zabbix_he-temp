#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
backup_ispmanager_v2.py — ШАБЛОН: полный pull-бэкап хоста с ISPManager на NAS.

Что делает (всё по SSH с NAS, на хосте-источнике НИЧЕГО не изменяется):
  1. Автообнаружение сайтов и БД через mgrctl (новые сайты/БД подхватываются сами).
  2. Дамп каждой БД: mysqldump | gzip -> <BASE_DIR>/<дата>/db/<база>.sql.gz (стриминг, без промежуточных файлов на источнике).
  3. Сайты: один rsync -az -R всех docroot'ов webdomain'ов -> <BASE_DIR>/<дата>/var/www/... (структура сохраняется).
  4. manifest.json + лог-файл кладутся ВНУТРЬ каталога бэкапа.
  5. Верификация: rc rsync, gzip -t и размер каждого дампа.
  6. Retention: хранятся последние KEEP_COPIES каталогов-дат, старые удаляются.
  7. Метрики в Zabbix trapper (отправляются и при ошибке тоже).

Запуск: python3 backup_ispmanager_v2.py   (от root, с NAS)
Cron:   по расписанию через cron NAS (например, вт и пт 06:00:  0 6 * * 2,5 root python3 <путь>/backup_ispmanager_v2.py)

Перед первым запуском заполните все значения с пометкой CHANGE_ME.
"""

import fcntl
import glob
import json
import logging
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time

# ============================ НАСТРОЙКИ ====================================

# --- источник (хост с ISPManager) --- [CHANGE_ME]
SSH_HOST = "CHANGE_ME"                # адрес хоста-источника
SSH_PORT = 22                         # порт SSH источника
SSH_USER = "root"                     # пользователь SSH на источнике
SSH_KEY = "/root/.ssh/id_ed25519"     # приватный ключ на NAS, авторизованный на источнике
SSH_KNOWN_HOSTS = "/root/.ssh/known_hosts"

# --- куда класть бэкапы на NAS --- [CHANGE_ME: путь к тому/шаре на NAS]
BASE_DIR = "/volume1/Web_backup/ISPManager"
DATE_FMT = "%Y-%m-%d"
KEEP_COPIES = 4                       # сколько полных бэкапов хранить (retention по количеству)

# --- обнаружение через mgrctl ---
# Путь к mgrctl на источнике (стандартный для ISPmanager 5: /usr/local/mgr5/sbin/mgrctl)
REMOTE_MGRCTL = "/usr/local/mgr5/sbin/mgrctl -m ispmgr"
ONLY_ACTIVE_SITES = False             # True = только active=on webdomain'ы
DB_EXCLUDE = ("information_schema", "performance_schema", "mysql", "sys")
DB_FALLBACK_CMD = "mysql -N -B -e 'show databases'"   # если mgrctl db недоступен

# --- mysqldump (флаг charset НЕ ставим — базы могут быть в разных кодировках) ---
DUMP_OPTS = ("--single-transaction --quick --routines --triggers "
             "--events --hex-blob --max-allowed-packet=64M")

# --- rsync ---
RSYNC_EXCLUDES = []                   # например ["--exclude=*.log"] — применяется к сайтам
USE_LINK_DEST = True                  # дедупликация с предыдущим бэкапом (hardlinks):
                                      # переносятся только изменения, каждый каталог = полный снапшот

# --- надёжность ---
RETRIES = 4                           # попыток на каждый SSH-шаг (источник может сбрасывать handshake)
RETRY_DELAY = 15                      # сек между попытками
CMD_TIMEOUT = 1800                    # сек на команду discovery
DUMP_TIMEOUT = 86400                  # сек на дамп одной БД (большие БД по медленному каналу)

# --- Zabbix trapper --- [CHANGE_ME]
ZABBIX_SERVER = "CHANGE_ME"           # адрес Zabbix-сервера (траппер, порт 10051)
ZABBIX_PORT = 10051
ZABBIX_HOSTNAME = "CHANGE_ME"         # имя хоста в Zabbix, куда придут метрики
ZBX_PREFIX = "ispmgr.backup"          # префикс ключей элементов данных
ZBX_TIMEOUT = 10

# --- прочее ---
LOCK_FILE = "/tmp/backup_ispmanager_v2.lock"
LOG_NAME = "backup.log"               # лог внутри каталога бэкапа
MANIFEST_NAME = "manifest.json"

# ===========================================================================

log = logging.getLogger("backup_ispmgr_v2")


def setup_logging(log_dir):
    log.setLevel(logging.INFO)
    log.handlers.clear()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    os.makedirs(log_dir, exist_ok=True)
    fh = logging.FileHandler(os.path.join(log_dir, LOG_NAME), encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    log.addHandler(sh)


def acquire_lock():
    fd = open(LOCK_FILE, "w")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except IOError:
        log.error("Уже выполняется другой бэкап (lock %s) — выходим.", LOCK_FILE)
        sys.exit(0)
    return fd


# ------------------------------- SSH ---------------------------------------

SSH_BASE = [
    "ssh", "-p", str(SSH_PORT),
    "-i", SSH_KEY,
    "-o", "BatchMode=yes",
    "-o", "StrictHostKeyChecking=accept-new",
    "-o", "UserKnownHostsFile=" + SSH_KNOWN_HOSTS,
    # ControlMaster: ОДНА ssh-сессия на весь бэкап (не каждая команда открывает новое
    # соединение) — критично для источников, сбрасывающих частые handshakes
    "-o", "ControlMaster=auto",
    "-o", "ControlPath=/tmp/.ispmgr-bk-cm-%r@%h:%p",
    "-o", "ControlPersist=900",
]


def is_transient(rc, out, err):
    """Сетевые сбои, которые стоит перезапустить (а не считать ошибкой бэкапа)."""
    blob = (out or "") + (err or "")
    return rc == 255 or "kex_exchange" in blob or "Connection reset" in blob or \
        "Connection closed" in blob or "connection unexpectedly closed" in blob


def ssh_run(remote_cmd, timeout=CMD_TIMEOUT, stdin_data=None, stdout_file=None):
    """Выполнить команду на источнике. Возвращает (rc, stdout, stderr). Ретраи на сбоях сети."""
    last = (None, "", "")
    for attempt in range(1, RETRIES + 1):
        out_f = None
        try:
            if stdout_file:
                out_f = open(stdout_file, "wb")
            p = subprocess.run(
                SSH_BASE + ["-o", "ConnectTimeout=20", SSH_USER + "@" + SSH_HOST, remote_cmd],
                stdout=out_f if out_f else subprocess.PIPE, stderr=subprocess.PIPE,
                stdin=subprocess.PIPE, timeout=timeout)
            out = open(stdout_file, "rb").read().decode(errors="replace") if stdout_file else (p.stdout or b"").decode(errors="replace")
            err = (p.stderr or b"").decode(errors="replace")
            rc = p.returncode
        except subprocess.TimeoutExpired:
            rc, out, err = 124, "", "timeout after %ss" % timeout
        finally:
            if out_f:
                out_f.close()
        if rc == 0 or not is_transient(rc, out, err):
            return rc, out, err
        last = (rc, out, err)
        log.warning("SSH-шаг завершился rc=%s (попытка %d/%d), повтор через %sс: %s",
                    rc, attempt, RETRIES, RETRY_DELAY, (err or out).strip()[:200])
        time.sleep(RETRY_DELAY)
    return last


# --------------------------- DISCOVERY (mgrctl) ----------------------------

KV_RE = re.compile(r"(\w+)=(\S*)")


def parse_mgrctl(text):
    """Разбор plain-вывода mgrctl: строки 'key=value key=value ...' -> список словарей."""
    recs = []
    for line in text.splitlines():
        line = line.strip()
        if "=" not in line or line.startswith("ERROR"):
            continue
        rec = dict(KV_RE.findall(line))
        if rec:
            recs.append(rec)
    return recs


def discover():
    """Сайты и БД с источника. Приоритет — mgrctl (единый источник ISPmanager)."""
    rc, out, err = ssh_run(REMOTE_MGRCTL + " webdomain")
    if rc != 0:
        raise RuntimeError("mgrctl webdomain failed rc=%s: %s" % (rc, err.strip()[:300]))
    sites = []
    for r in parse_mgrctl(out):
        if "name" not in r or "docroot" not in r:
            continue
        if ONLY_ACTIVE_SITES and r.get("active") != "on":
            continue
        sites.append({"name": r["name"], "owner": r.get("owner", ""),
                      "docroot": r["docroot"].rstrip("/"),
                      "active": r.get("active", "")})

    rc, out, err = ssh_run(REMOTE_MGRCTL + " db")
    dbs = []
    seen_db = set()
    if rc == 0:
        for r in parse_mgrctl(out):
            if "name" in r and r["name"] not in DB_EXCLUDE:
                dbs.append({"name": r["name"], "owner": r.get("owner", ""),
                            "size_isp_mb": r.get("size", "")})
                seen_db.add(r["name"])
    # union: БД, существующие в mysql, но не зарегистрированные в ISPmanager
    rc2, out2, err2 = ssh_run(DB_FALLBACK_CMD)
    if rc2 == 0:
        for n in out2.splitlines():
            n = n.strip()
            if n and n not in DB_EXCLUDE and n not in seen_db:
                log.info("БД '%s' не зарегистрирована в ISPmanager — включаю в бэкап", n)
                dbs.append({"name": n, "owner": "", "size_isp_mb": ""})
                seen_db.add(n)
    if not dbs:  # mgrctl недоступен и fallback не дал ничего — падаем
        raise RuntimeError("Не удалось получить список БД: %s" % (err2 or err).strip()[:300])

    rc, uout, uerr = ssh_run(REMOTE_MGRCTL + " user")
    users = []
    if rc == 0:
        for r in parse_mgrctl(uout):
            if "name" in r:
                users.append({"name": r["name"], "active": r.get("active", ""),
                              "backup": r.get("backup", ""),
                              "quota_used_mb": r.get("quota_used", "")})
    else:
        log.warning("mgrctl user недоступен (rc=%s) — пользователи не попадут в manifest", rc)

    if not sites or not dbs:
        raise RuntimeError("Discovery вернул пустой список сайтов или БД (sites=%d, dbs=%d)" % (len(sites), len(dbs)))
    return sites, dbs, users


# ------------------------------ BACKUP STEPS -------------------------------

def dump_database(db, dest_path):
    """Стриминговый дамп одной БД: mysqldump | gzip -> локальный файл на NAS."""
    remote = "mysqldump %s %s | gzip -c" % (DUMP_OPTS, db["name"])
    rc, out, err = ssh_run(remote, timeout=DUMP_TIMEOUT, stdin_data=b"", stdout_file=dest_path)
    if rc != 0:
        return False, "rc=%s: %s" % (rc, (err or out).strip()[:200])
    if not os.path.exists(dest_path) or os.path.getsize(dest_path) == 0:
        return False, "dump file is empty/missing"
    g = subprocess.run(["gzip", "-t", dest_path], capture_output=True)
    if g.returncode != 0:
        return False, "gzip -t failed: %s" % (g.stderr or b"").decode(errors="replace").strip()[:200]
    return True, ""


def find_previous_backup(current_dir):
    """Новейший из предыдущих снапшотов (по маске YYYY-MM-DD) для --link-dest."""
    prev = sorted(d for d in glob.glob(os.path.join(BASE_DIR, "*"))
                  if os.path.isdir(d) and re.match(r"^\d{4}-\d{2}-\d{2}$", os.path.basename(d))
                  and os.path.abspath(d) != os.path.abspath(current_dir))
    return prev[-1] if prev else None


def run_rsync(sites, date_dir):
    """Один rsync на все docroot'ы (-R сохраняет var/www/<user>/.../www/<domain>)."""
    docroots = []
    seen = set()
    for s in sites:
        if s["docroot"] and s["docroot"] not in seen:
            seen.add(s["docroot"])
            docroots.append(s["docroot"])
    # rsync remote-спецификации: первый "user@host:/./path", остальные ":/./path"
    specs = ["%s@%s:/./%s" % (SSH_USER, SSH_HOST, docroots[0].lstrip("/"))]
    specs += [":/./" + d.lstrip("/") for d in docroots[1:]]
    cmd = ["rsync", "-az", "--stats", "--numeric-ids", "--relative",
           "-e", " ".join(SSH_BASE)]
    for ex in RSYNC_EXCLUDES:
        cmd.append(ex)
    if USE_LINK_DEST:
        prev = find_previous_backup(date_dir)
        if prev:
            cmd.append("--link-dest=" + prev)
            log.info("link-dest: %s (инкрементально)", prev)
        else:
            log.info("Предыдущего бэкапа нет — полная копия")
    cmd += specs + [date_dir + "/"]
    log.info("rsync: %d docroot(ов) -> %s", len(docroots), date_dir)
    p = subprocess.run(cmd, capture_output=True, timeout=None)
    output = (p.stdout or b"").decode(errors="replace") + (p.stderr or b"").decode(errors="replace")
    stats = parse_rsync_stats(output)
    return p.returncode, output, stats


def parse_rsync_stats(output):
    """Числа из вывода rsync --stats."""
    def num(pat):
        m = re.search(pat, output)
        return int(m.group(1).replace(",", "")) if m else 0
    return {
        "transferred_files": num(r"Number of regular files transferred: ([\d,]+)"),
        "transferred_bytes": num(r"Total transferred file size: ([\d,]+)"),
        "total_files": num(r"Number of files: ([\d,]+)"),
        "total_size": num(r"Total file size: ([\d,]+)"),
    }


def count_issues(output):
    """Ошибки/предупреждения в выводе rsync (для метрик Zabbix)."""
    errors = len(re.findall(r"^\s*rsync error:", output, re.M))
    warnings = len(re.findall(r"^\s*(rsync warning:|file has vanished:|file has changed:)", output, re.M))
    return errors, warnings


def dir_size_dedup(path):
    """Размер и число файлов каталога; hardlinks (link-dest) считаются один раз."""
    total = 0
    files = 0
    seen = set()
    for root, _dirs, names in os.walk(path):
        for n in names:
            fp = os.path.join(root, n)
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            files += 1
            key = (st.st_dev, st.st_ino)
            if key not in seen:
                seen.add(key)
                if not os.path.islink(fp):
                    total += st.st_size
    return total, files


# ------------------------------- RETENTION ---------------------------------

def retention():
    """Хранить последние KEEP_COPIES снапшотов (по маске YYYY-MM-DD), старые удалить."""
    dirs = sorted(d for d in glob.glob(os.path.join(BASE_DIR, "*"))
                  if os.path.isdir(d) and re.match(r"^\d{4}-\d{2}-\d{2}$", os.path.basename(d)))
    removed = []
    for d in dirs[:-KEEP_COPIES] if KEEP_COPIES > 0 else []:
        log.info("Retention: удаляю старый бэкап %s (хранится %d)", d, KEEP_COPIES)
        shutil.rmtree(d, ignore_errors=True)
        removed.append(d)
    return removed


# -------------------------------- ZABBIX -----------------------------------

def send_zabbix(metrics):
    """Trapper по протоколу ZBXD напрямую (zabbix_sender на NAS может отсутствовать).
    Протокол: 'ZBXD\\x01' + 8 байт little-endian длины + JSON."""
    data = json.dumps({
        "request": "sender data",
        "clock": int(time.time()),
        "data": [{"host": ZABBIX_HOSTNAME, "key": k, "value": str(v)}
                 for k, v in metrics.items()],
    }).encode("utf-8")
    packet = b"ZBXD\x01" + struct.pack("<Q", len(data)) + data
    try:
        with socket.create_connection((ZABBIX_SERVER, ZABBIX_PORT), timeout=ZBX_TIMEOUT) as s:
            s.sendall(packet)
            resp = s.recv(4096)
        ok = b'"failed":0' in resp or b"failed: 0" in resp
        (log.info if ok else log.error)(
            "Zabbix %s: %s", "принял" if ok else "НЕ принял",
            resp.decode(errors="replace").strip())
    except Exception as e:
        log.error("Ошибка отправки в Zabbix: %s", e)


# --------------------------------- MAIN ------------------------------------

def main():
    os.makedirs(BASE_DIR, exist_ok=True)
    lock = acquire_lock()
    date = time.strftime(DATE_FMT)
    date_dir = os.path.join(BASE_DIR, date)
    db_dir = os.path.join(date_dir, "db")
    os.makedirs(db_dir, exist_ok=True)
    setup_logging(date_dir)
    log.info("=== Старт бэкапа ISPManager: %s -> %s ===", SSH_HOST, date_dir)

    t0 = time.time()
    metrics = {ZBX_PREFIX + ".status": 0}
    errors, warnings = 0, 0
    manifest = {"date": date, "source": SSH_HOST, "started": time.strftime("%Y-%m-%d %H:%M:%S")}

    try:
        sites, dbs, users = discover()
        log.info("Discovery: %d сайт(ов), %d БД, %d пользователей", len(sites), len(dbs), len(users))
        manifest["sites"] = sites
        manifest["databases"] = dbs
        manifest["users"] = users
        site_count, db_count = len(sites), len(dbs)
    except Exception as e:
        log.error("Discovery failed: %s", e)
        send_zabbix({ZBX_PREFIX + ".status": 0, ZBX_PREFIX + ".last_date": date,
                     ZBX_PREFIX + ".timestamp": int(time.time()),
                     ZBX_PREFIX + ".duration": int(time.time() - t0),
                     ZBX_PREFIX + ".errors": 1})
        raise

    # --- базы данных ---
    dumps = []
    for db in dbs:
        dest = os.path.join(db_dir, db["name"] + ".sql.gz")
        ok, why = dump_database(db, dest)
        size = os.path.getsize(dest) if ok and os.path.exists(dest) else 0
        dumps.append({"name": db["name"], "ok": ok, "size": size, "error": why})
        if ok:
            log.info("DB ok: %-18s %.1f MiB", db["name"], size / 1048576.0)
        else:
            errors += 1
            log.error("DB FAIL: %s — %s", db["name"], why)
    manifest["dumps"] = dumps

    # --- сайты ---
    rsync_rc, rsync_out, rstats = run_rsync(sites, date_dir)
    r_err, r_warn = count_issues(rsync_out)
    errors += r_err
    warnings += r_warn
    manifest["rsync"] = {"rc": rsync_rc, "stats": rstats}
    if r_warn:
        log.warning("rsync warnings: %d", r_warn)
    if rsync_rc == 24:
        # код 24 = "files vanished" на живом сайте — штатная ситуация, не ошибка
        log.warning("rsync rc=24 (файлы изменились в момент копирования) — не критично")
    elif rsync_rc != 0:
        errors += 1
        log.error("rsync rc=%s:\n%s", rsync_rc, rsync_out[-2000:])
    else:
        log.info("rsync ok: перенесено файлов=%s (%s байт), всего файлов в снапшоте=%s",
                 rstats["transferred_files"], rstats["transferred_bytes"], rstats["total_files"])

    # --- верификация и итоги ---
    total_bytes, total_files = dir_size_dedup(date_dir)
    duration = int(time.time() - t0)
    status = 1 if (errors == 0 and rsync_rc in (0, 24) and all(d["ok"] for d in dumps)) else 0

    # --- retention (после успешного бэкапа) ---
    removed = retention() if status else []

    manifest.update({
        "finished": time.strftime("%Y-%m-%d %H:%M:%S"),
        "duration_sec": duration,
        "status": status,
        "errors": errors,
        "warnings": warnings,
        "total_bytes_on_disk": total_bytes,
        "total_files": total_files,
        "link_dest_used": find_previous_backup(date_dir) if USE_LINK_DEST else None,
        "retention_keep": KEEP_COPIES,
        "removed": removed,
    })
    try:
        with open(os.path.join(date_dir, MANIFEST_NAME), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log.error("Не удалось записать manifest.json: %s", e)

    metrics.update({
        ZBX_PREFIX + ".status": status,
        ZBX_PREFIX + ".duration": duration,
        ZBX_PREFIX + ".bytes": total_bytes,
        ZBX_PREFIX + ".files": total_files,
        ZBX_PREFIX + ".errors": errors,
        ZBX_PREFIX + ".warnings": warnings,
        ZBX_PREFIX + ".db_count": db_count,
        ZBX_PREFIX + ".site_count": site_count,
        ZBX_PREFIX + ".last_date": date,
        ZBX_PREFIX + ".timestamp": int(time.time()),
    })
    send_zabbix(metrics)

    log.info("=== Финиш: status=%s, %d c, %.2f GiB на диске, %d файлов, errors=%d, warnings=%d, удалено старых=%d ===",
             status, duration, total_bytes / 1073741824.0, total_files, errors, warnings, len(removed))
    return 0 if status else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log.exception("Критическая ошибка бэкапа")
        sys.exit(2)
