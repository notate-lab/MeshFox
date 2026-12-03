#!/usr/bin/env python3
"""MeshFox

各PCのSQLiteログを読み取り、cr-sqlite(CRDT)で複数端末間をマージする。
端末間の転送は OneDrive 内の端末別 jsonl ファイルで行う。
DBファイル自体は OneDrive に置かない。

コマンド:
  setup   cr-sqlite拡張の取得とローカルDBの初期化
  once    1回だけ同期
  run     常駐(interval_seconds ごとに同期)
  status  状態表示
  dump    マージ済みデータを jsonl に書き出す
"""
import argparse
import base64
import fnmatch
import hashlib
import json
import logging
import logging.handlers
import os
import platform
import re
import shutil
import socket
import sqlite3
import struct
import sys
import tempfile
import time
import urllib.request
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path

BASE = Path(__file__).resolve().parent
VENDOR = BASE / "vendor"
CRSQLITE_VERSION = "v0.16.3"
FORMAT_VERSION = 1
DEFAULT_PATTERNS = ["*.db", "*.sqlite", "*.sqlite3", "*.db3"]
SQLITE_MAGIC = b"SQLite format 3\x00"
IS_WIN = os.name == "nt"

log = logging.getLogger("MeshFox")


class ConfigError(Exception):
    pass


# ---------------------------------------------------------------- 設定
def expand(p):
    s = os.path.expandvars(os.path.expanduser(str(p)))
    if re.search(r"%[^%\\/]+%", s):
        raise ConfigError(f"環境変数が未定義です: {p}")
    return s


def default_local_db():
    if IS_WIN:
        root = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    else:
        root = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return str(Path(root) / "MeshFox" / "sync.db")


def load_config(path):
    try:
        import yaml
    except ImportError:
        raise ConfigError("PyYAML が未インストールです: pip install pyyaml")
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"設定ファイルがありません: {p}")
    with open(p, encoding="utf-8-sig") as f:
        user = yaml.safe_load(f) or {}
    cfg = {
        "device_name": "",
        "shared_dir": "",
        "local_db": default_local_db(),
        "interval_seconds": 30,
        "source_dirs": [],
        "include_tables": [],
        "exclude_tables": [],
        "propagate_deletes": True,
        "compact_threshold_mb": 50,
    }
    cfg.update({k: v for k, v in user.items() if v is not None})
    if not cfg["shared_dir"]:
        raise ConfigError("shared_dir が未設定です")
    if not cfg["source_dirs"]:
        raise ConfigError("source_dirs が未設定です(SQLiteのあるフォルダを指定してください)")
    name = cfg["device_name"] or socket.gethostname()
    cfg["device_name"] = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    cfg["shared_dir"] = Path(expand(cfg["shared_dir"]))
    cfg["local_db"] = Path(expand(cfg["local_db"]))
    return cfg


# ---------------------------------------------------------------- cr-sqlite 拡張
def ext_asset():
    m = platform.machine().lower()
    bits64 = struct.calcsize("P") == 8
    if sys.platform.startswith("win"):
        return "crsqlite-win-x86_64" if bits64 else "crsqlite-win-i686"
    if sys.platform == "darwin":
        return "crsqlite-darwin-aarch64" if m in ("arm64", "aarch64") else "crsqlite-darwin-x86_64"
    return "crsqlite-linux-aarch64" if m in ("arm64", "aarch64") else "crsqlite-linux-x86_64"


def ext_filename():
    if IS_WIN:
        return "crsqlite.dll"
    return "crsqlite.dylib" if sys.platform == "darwin" else "crsqlite.so"


def ensure_extension():
    asset = ext_asset()
    target = VENDOR / ext_filename()
    marker = VENDOR / ".asset"
    if target.exists() and marker.exists() and marker.read_text().strip() == asset:
        return target
    VENDOR.mkdir(parents=True, exist_ok=True)
    url = f"https://github.com/vlcn-io/cr-sqlite/releases/download/{CRSQLITE_VERSION}/{asset}.zip"
    log.info("cr-sqlite を取得します: %s", url)
    with tempfile.TemporaryDirectory() as td:
        zp = Path(td) / "ext.zip"
        urllib.request.urlretrieve(url, zp)
        with zipfile.ZipFile(zp) as z:
            names = [n for n in z.namelist() if Path(n).name.startswith("crsqlite")]
            if not names:
                raise RuntimeError("zip に crsqlite が見つかりません")
            with z.open(names[0]) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
    marker.write_text(asset)
    return target


# ---------------------------------------------------------------- DB
def open_db(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    ext = ensure_extension()
    db = sqlite3.connect(str(path), isolation_level=None, timeout=30)
    if not hasattr(db, "enable_load_extension"):
        raise RuntimeError("この Python は SQLite 拡張のロードに対応していません。python.org 版の Python を使ってください。")
    db.enable_load_extension(True)
    db.load_extension(str(ext))
    db.enable_load_extension(False)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=30000")
    return db


def close_db(db):
    try:
        db.execute("select crsql_finalize()").fetchall()
    except Exception:
        pass
    db.close()


@contextmanager
def tx(db):
    db.execute("BEGIN")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        try:
            db.execute("ROLLBACK")
        except Exception:
            pass
        raise


def init_schema(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS records("
        "id TEXT NOT NULL PRIMARY KEY, device TEXT, src TEXT, tbl TEXT,"
        "rowkey TEXT, data TEXT, hash TEXT)"
    )
    db.execute("CREATE INDEX IF NOT EXISTS records_loc ON records(device, src, tbl)")
    db.execute("SELECT crsql_as_crr('records')").fetchall()
    db.execute("CREATE TABLE IF NOT EXISTS sync_state(k TEXT PRIMARY KEY, v TEXT)")


def st_get(db, k):
    r = db.execute("select v from sync_state where k=?", (k,)).fetchone()
    return r[0] if r else None


def st_set(db, k, v):
    db.execute(
        "insert into sync_state(k,v) values(?,?) on conflict(k) do update set v=excluded.v",
        (k, v),
    )


def own_site_id(db):
    return db.execute("select crsql_site_id()").fetchone()[0]


# ---------------------------------------------------------------- JSON ヘルパ
def _enc(o):
    if isinstance(o, (bytes, bytearray, memoryview)):
        return {"$b64": base64.b64encode(bytes(o)).decode("ascii")}
    raise TypeError(f"unserializable: {type(o)}")


def jdump(o):
    return json.dumps(o, ensure_ascii=False, separators=(",", ":"), default=_enc)


def dec_val(v):
    if isinstance(v, dict) and "$b64" in v:
        return base64.b64decode(v["$b64"])
    return v


def b64(b):
    return base64.b64encode(bytes(b)).decode("ascii")


def unb64(s):
    return base64.b64decode(s)


# ---------------------------------------------------------------- 取り込み元 SQLite の読み取り
def qi(name):
    return '"' + name.replace('"', '""') + '"'


def is_sqlite_file(p):
    try:
        with open(p, "rb") as f:
            return f.read(16) == SQLITE_MAGIC
    except OSError:
        return False


def iter_source_files(cfg):
    exclude = set()
    try:
        exclude.add(cfg["local_db"].resolve())
    except OSError:
        pass
    for d in cfg["source_dirs"]:
        if isinstance(d, str):
            d = {"path": d}
        root = Path(expand(d["path"]))
        if not root.is_dir():
            log.warning("フォルダが見つかりません: %s", root)
            continue
        name = d.get("name") or root.name or "src"
        patterns = d.get("patterns") or DEFAULT_PATTERNS
        it = root.rglob("*") if d.get("recursive") else root.glob("*")
        for p in sorted(it):
            if not p.is_file():
                continue
            if not any(fnmatch.fnmatch(p.name.lower(), pt.lower()) for pt in patterns):
                continue
            try:
                if p.resolve() in exclude:
                    continue
            except OSError:
                continue
            if not is_sqlite_file(p):
                continue
            yield f"{name}/{p.relative_to(root).as_posix()}", p


def source_signature(p):
    parts = []
    for suffix in ("", "-wal"):
        q = Path(str(p) + suffix)
        try:
            s = q.stat()
            parts.append(f"{s.st_mtime_ns}:{s.st_size}")
        except OSError:
            parts.append("-")
    return "|".join(parts)


def snapshot(p, tmpdir):
    """稼働中のDBでも一貫したスナップショットを一時ファイルに作る"""
    dst = Path(tmpdir) / "snap.db"
    try:
        src = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
        try:
            out = sqlite3.connect(str(dst))
            src.backup(out)
            out.close()
        finally:
            src.close()
        return dst
    except sqlite3.Error:
        # 読み取り専用で開けない場合はファイルごとコピー
        tmp = Path(tmpdir) / "copy.db"
        shutil.copy2(p, tmp)
        for suf in ("-wal", "-shm"):
            q = Path(str(p) + suf)
            if q.exists():
                shutil.copy2(q, str(tmp) + suf)
        return tmp


def list_tables(conn):
    rows = conn.execute(
        "select name, sql from sqlite_master where type='table' and name not like 'sqlite_%'"
    ).fetchall()
    vts = [n for n, s in rows if s and s.lstrip().upper().startswith("CREATE VIRTUAL TABLE")]
    skip = set(vts)
    for n, _ in rows:
        if any(n.startswith(v + "_") for v in vts):
            skip.add(n)
    return [n for n, _ in rows if n not in skip]


def table_allowed(cfg, t):
    inc = cfg["include_tables"]
    exc = cfg["exclude_tables"]
    if inc and not any(fnmatch.fnmatch(t, g) for g in inc):
        return False
    return not any(fnmatch.fnmatch(t, g) for g in exc)


def read_rows(conn, t):
    """(rowkey_json, data_json) を返す。主キーがあれば主キー、なければ rowid をキーにする。"""
    info = conn.execute(f"pragma table_info({qi(t)})").fetchall()
    cols = [r[1] for r in info]
    pks = [r[1] for r in sorted((r for r in info if r[5] > 0), key=lambda r: r[5])]
    colsql = ", ".join(qi(c) for c in cols)
    if pks:
        idx = [cols.index(p) for p in pks]
        cur = conn.execute(f"select {colsql} from {qi(t)}")
        for row in cur:
            key = jdump([row[i] for i in idx])
            yield key, jdump(dict(zip(cols, row)))
    else:
        cur = conn.execute(f"select rowid, {colsql} from {qi(t)}")
        for row in cur:
            yield jdump([row[0]]), jdump(dict(zip(cols, row[1:])))


def ingest_file(db, cfg, src, path):
    """1つのSQLiteファイルを records テーブルに反映する。成功したら True。"""
    device = cfg["device_name"]
    with tempfile.TemporaryDirectory() as td:
        snap = snapshot(path, td)
        sc = sqlite3.connect(str(snap))
        sc.text_factory = lambda b: b.decode("utf-8", "replace")
        try:
            tables = [t for t in list_tables(sc) if table_allowed(cfg, t)]
            ok = True
            for t in tables:
                try:
                    ingest_table(db, cfg, device, src, t, sc)
                except Exception:
                    ok = False
                    log.exception("取り込み失敗: %s %s", src, t)
            if ok and cfg["propagate_deletes"]:
                known = {r[0] for r in db.execute(
                    "select distinct tbl from records where device=? and src=?", (device, src))}
                gone = known - set(tables)
                if gone:
                    with tx(db):
                        for t in gone:
                            db.execute("delete from records where device=? and src=? and tbl=?",
                                       (device, src, t))
                    log.info("消えたテーブルを削除: %s %s", src, sorted(gone))
            return ok
        finally:
            sc.close()


def ingest_table(db, cfg, device, src, t, sc):
    existing = {
        r[0]: r[1]
        for r in db.execute(
            "select id, hash from records where device=? and src=? and tbl=?", (device, src, t))
    }
    seen = set()
    n_ins = n_upd = 0
    with tx(db):
        for rowkey, data in read_rows(sc, t):
            rid = f"{device}|{src}|{t}|{rowkey}"
            h = hashlib.sha1(data.encode("utf-8")).hexdigest()
            seen.add(rid)
            old = existing.get(rid)
            if old is None:
                db.execute(
                    "insert into records(id,device,src,tbl,rowkey,data,hash) values(?,?,?,?,?,?,?)",
                    (rid, device, src, t, rowkey, data, h))
                n_ins += 1
            elif old != h:
                db.execute("update records set data=?, hash=? where id=?", (data, h, rid))
                n_upd += 1
        n_del = 0
        if cfg["propagate_deletes"]:
            for rid in existing.keys() - seen:
                db.execute("delete from records where id=?", (rid,))
                n_del += 1
    if n_ins or n_upd or n_del:
        log.info("%s %s: +%d ~%d -%d", src, t, n_ins, n_upd, n_del)


def ingest_all(db, cfg):
    for src, path in iter_source_files(cfg):
        sig = source_signature(path)
        if st_get(db, "srcsig:" + src) == sig:
            continue
        try:
            if ingest_file(db, cfg, src, path):
                st_set(db, "srcsig:" + src, sig)
        except Exception:
            log.exception("ソース読み取り失敗: %s", path)


# ---------------------------------------------------------------- 変更の書き出し / 取り込み
CH_SELECT = (
    'select "table", pk, cid, val, col_version, db_version, site_id, cl, seq '
    "from crsql_changes where site_id = crsql_site_id() and db_version > ? "
    "order by db_version, seq"
)


def change_line(r):
    t, pk, cid, val, cv, dv, sid, cl, seq = r
    return jdump([t, b64(pk), cid, val, cv, dv, b64(sid), cl, seq]) + "\n"


def own_file(db, cfg):
    name = st_get(db, "export_file")
    if not name:
        name = f"changes-{cfg['device_name']}-{own_site_id(db).hex()[:8]}.jsonl"
        st_set(db, "export_file", name)
    return cfg["shared_dir"] / name


def write_file_atomic(path, lines, header):
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write((jdump(header) + "\n").encode("utf-8"))
        for ln in lines:
            f.write(ln.encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())
    for i in range(10):
        try:
            os.replace(tmp, path)
            return True
        except PermissionError:
            time.sleep(1)
    log.warning("置き換えできませんでした(次回再試行): %s", path)
    return False


def export_changes(db, cfg):
    shared = cfg["shared_dir"]
    shared.mkdir(parents=True, exist_ok=True)
    path = own_file(db, cfg)
    last = int(st_get(db, "export_db_version") or 0)
    gen = st_get(db, "export_gen")
    header_ok = False
    if gen and path.exists():
        try:
            with open(path, "rb") as f:
                h = json.loads(f.readline().decode("utf-8"))
            header_ok = h.get("_gen") == gen
        except Exception:
            header_ok = False

    limit = cfg["compact_threshold_mb"] * 1024 * 1024
    too_big = header_ok and limit > 0 and path.stat().st_size > limit
    if not header_ok or too_big:
        rows = db.execute(CH_SELECT, (0,)).fetchall()
        gen = uuid.uuid4().hex
        header = {"_gen": gen, "fmt": FORMAT_VERSION, "device": cfg["device_name"],
                  "site_id": b64(own_site_id(db))}
        if write_file_atomic(path, [change_line(r) for r in rows], header):
            st_set(db, "export_gen", gen)
            st_set(db, "export_db_version", str(max([r[5] for r in rows], default=last)))
            log.info("変更ファイルを再作成: %s (%d 件)", path.name, len(rows))
        return

    rows = db.execute(CH_SELECT, (last,)).fetchall()
    if not rows:
        return
    with open(path, "ab+") as f:
        f.seek(0, os.SEEK_END)
        if f.tell() > 0:
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                f.write(b"\n")
        f.seek(0, os.SEEK_END)
        f.write("".join(change_line(r) for r in rows).encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())
    st_set(db, "export_db_version", str(max(r[5] for r in rows)))
    log.info("変更を書き出し: %d 件", len(rows))


INSERT_CH = (
    'insert into crsql_changes("table", pk, cid, val, col_version, db_version, site_id, cl, seq) '
    "values (?,?,?,?,?,?,?,?,?)"
)


def import_changes(db, cfg):
    shared = cfg["shared_dir"]
    if not shared.is_dir():
        return
    mine = own_file(db, cfg).name
    me = own_site_id(db)
    for path in sorted(shared.glob("changes-*.jsonl")):
        if path.name == mine:
            continue
        try:
            import_one(db, path, me)
        except Exception:
            log.exception("取り込み失敗: %s", path.name)


def import_one(db, path, me):
    key = "file:" + path.name
    st = json.loads(st_get(db, key) or "{}")
    with open(path, "rb") as f:
        hline = f.readline()
        if not hline.endswith(b"\n"):
            return
        header = json.loads(hline.decode("utf-8"))
        if header.get("fmt", 1) > FORMAT_VERSION:
            log.warning("新しい形式のためスキップ: %s", path.name)
            return
        gen = header.get("_gen")
        size = path.stat().st_size
        offset = st.get("offset", 0)
        if st.get("gen") != gen or offset < len(hline) or offset > size:
            offset = len(hline)
        f.seek(offset)
        total = 0
        batch = []
        pos = offset

        def flush():
            nonlocal batch, total
            if not batch:
                return
            with tx(db):
                db.executemany(INSERT_CH, batch)
            total += len(batch)
            batch = []

        while True:
            line = f.readline()
            if not line:
                break
            if not line.endswith(b"\n"):
                break  # 書き込み途中の行は次回に回す
            pos += len(line)
            try:
                t, pk, cid, val, cv, dv, sid, cl, seq = json.loads(line.decode("utf-8"))
                sid = unb64(sid)
                if sid == me:
                    continue
                batch.append((t, unb64(pk), cid, dec_val(val), cv, dv, sid, cl, seq))
            except Exception:
                log.warning("不正な行をスキップ: %s", path.name)
                continue
            if len(batch) >= 5000:
                flush()
                st_set(db, key, json.dumps({"gen": gen, "offset": pos}))
        flush()
        st_set(db, key, json.dumps({"gen": gen, "offset": pos}))
        if total:
            log.info("取り込み: %s から %d 件", path.name, total)


# ---------------------------------------------------------------- 1サイクル / 常駐
def cycle(cfg):
    db = open_db(cfg["local_db"])
    try:
        init_schema(db)
        ingest_all(db, cfg)
        export_changes(db, cfg)
        import_changes(db, cfg)
    finally:
        close_db(db)


class SingleInstance:
    def __init__(self, path):
        self.f = open(path, "a+")
        try:
            if IS_WIN:
                import msvcrt
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("すでに起動しています。")


def setup_logging(cfg, verbose=False):
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(sh)
    try:
        cfg["local_db"].parent.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            cfg["local_db"].parent / "sync.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)
    except OSError:
        pass


def cmd_setup(cfg):
    ensure_extension()
    db = open_db(cfg["local_db"])
    try:
        init_schema(db)
        log.info("device=%s site_id=%s", cfg["device_name"], own_site_id(db).hex())
    finally:
        close_db(db)
    cfg["shared_dir"].mkdir(parents=True, exist_ok=True)
    srcs = list(iter_source_files(cfg))
    log.info("検出したSQLiteファイル: %d 件", len(srcs))
    for s, p in srcs:
        log.info("  %s", p)
    if not srcs:
        log.warning("SQLiteファイルが見つかりません。config.yaml の source_dirs を確認してください。")
    log.info("セットアップ完了。shared_dir=%s local_db=%s", cfg["shared_dir"], cfg["local_db"])


def cmd_run(cfg):
    lock = SingleInstance(cfg["local_db"].parent / "sync.lock")  # noqa: F841
    interval = max(5, int(cfg["interval_seconds"]))
    log.info("常駐開始 (間隔 %d 秒)", interval)
    while True:
        try:
            cycle(cfg)
        except Exception:
            log.exception("同期サイクル失敗")
        time.sleep(interval)


def cmd_status(cfg):
    db = open_db(cfg["local_db"])
    try:
        init_schema(db)
        print(f"device: {cfg['device_name']}  site_id: {own_site_id(db).hex()}")
        print("records:")
        for dev, n in db.execute("select device, count(*) from records group by device order by device"):
            print(f"  {dev}: {n}")
        print("取り込み状況:")
        for k, v in db.execute("select k, v from sync_state where k like 'file:%' order by k"):
            print(f"  {k[5:]}: {json.loads(v).get('offset')} bytes")
        print(f"書き出し済み db_version: {st_get(db, 'export_db_version')}")
    finally:
        close_db(db)


def cmd_dump(cfg, out):
    db = open_db(cfg["local_db"])
    try:
        init_schema(db)
        n = 0
        with open(out, "w", encoding="utf-8") as f:
            for dev, src, tbl, rowkey, data in db.execute(
                    "select device, src, tbl, rowkey, data from records order by device, src, tbl, id"):
                f.write(jdump({"device": dev, "src": src, "table": tbl,
                               "key": json.loads(rowkey), "data": json.loads(data)}) + "\n")
                n += 1
        print(f"{n} 件を書き出しました: {out}")
    finally:
        close_db(db)


def main():
    ap = argparse.ArgumentParser(description="MeshFox")
    ap.add_argument("command", choices=["setup", "once", "run", "status", "dump"])
    ap.add_argument("--config", default=str(BASE / "config.yaml"))
    ap.add_argument("--out", default="merged.jsonl")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    try:
        cfg = load_config(a.config)
    except ConfigError as e:
        print(f"設定エラー: {e}", file=sys.stderr)
        return 2
    setup_logging(cfg, a.verbose)
    try:
        if a.command == "setup":
            cmd_setup(cfg)
        elif a.command == "once":
            cycle(cfg)
        elif a.command == "run":
            cmd_run(cfg)
        elif a.command == "status":
            cmd_status(cfg)
        elif a.command == "dump":
            cmd_dump(cfg, a.out)
    except ConfigError as e:
        log.error("設定エラー: %s", e)
        return 2
    except Exception:
        log.exception("失敗")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
