#!/usr/bin/env python3
"""factordbのPRPをCMのecpp-mpiで証明し、証明書をfactordbへ送る(2026-10の新API、JSON-RPC 2.0)。

  候補の取得: primo_batch(証明書がまだ無いPRPを、桁数の小さい順に返す)
  着手前の確認: get_number(まだPRPか、他のプロジェクトが予約していないか)
  証明書の送信: upload_certificate(トークンのアカウントに記録される)

複数台で動かすときは --partition で担当を分ける。fid % N が一致する候補だけを取るので、
マシン間で連絡を取らなくても重複しない。例: 1台目 --partition 0/2、2台目 --partition 1/2
APIの規則: 毎秒数件・同時3本まで。429が返ったら待つ。idを1つずつ辿らない。
"""
import argparse
import ast
import contextlib
import logging
import os
import pathlib
import random
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time

import requests

RPC_URL = "https://factordb.com/rpc"
USER_AGENT = "factordb-ecpp/1.0"
TOKEN_FILE = pathlib.Path.home() / ".config/factordb/token"
DEFAULT_MIN_DIGITS = 3184
DEFAULT_CORES = 8
DEFAULT_POOL = 200      # 候補を一度に取る件数。この中から無作為に選ぶ(他の証明者とぶつかりにくくする)
DEFAULT_ECPP = "ecpp-mpi"
EXIT_REPEATED_FAILURE = 3   # systemdのRestartPreventExitStatusに指定し、失敗の繰り返しで再起動させない

logger = logging.getLogger("factordb-process")


class RpcError(Exception):
    """サーバーがJSON-RPCのerrorを返した(再試行しても変わらない)。"""

    def __init__(self, code, message):
        super().__init__(f"{message} (code {code})")
        self.code = code


class Rpc:
    def __init__(self, token=None):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self.token = token
        self._last = 0.0

    def call(self, method, params, auth=False, timeout=120, tries=8):
        headers = {}
        if auth and self.token:
            headers["X-Fdb-User-Token"] = self.token
        delay = 30
        for attempt in range(1, tries + 1):
            time.sleep(max(0.0, self._last + 1.0 - time.monotonic()))
            try:
                r = self.session.post(RPC_URL, headers=headers, timeout=timeout,
                                      json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
                self._last = time.monotonic()
                if r.status_code == 429 or r.status_code >= 500:
                    raise requests.HTTPError(f"HTTP {r.status_code}")
                body = r.json()
            except (requests.RequestException, ValueError) as e:
                self._last = time.monotonic()
                if attempt == tries:
                    raise
                logger.warning("%s に失敗 (%s)。%d秒後に再試行します (%d/%d)", method, e, delay, attempt, tries)
                time.sleep(delay)
                delay = min(delay * 2, 900)
                continue
            if body.get("error"):
                raise RpcError(body["error"].get("code"), body["error"].get("message"))
            return body["result"]


class Tasks:
    """状態: running(計算中・中断) / proved(証明書あり・未送信) / uploaded / failed / skipped"""

    def __init__(self, path):
        self.path = path
        with self._open() as c:
            c.execute("""create table if not exists tasks (
                fid integer primary key, digits integer not null, number text not null, term text,
                status text not null, elapsed_seconds real, note text, updated_at text not null)""")

    @contextlib.contextmanager
    def _open(self):
        c = sqlite3.connect(self.path)
        try:
            with c:
                yield c
        finally:
            c.close()

    def add(self, fid, digits, number, term, status, note=None):
        with self._open() as c:
            c.execute("insert into tasks values(?,?,?,?,?,null,?,datetime('now','localtime'))",
                      (fid, digits, number, term, status, note))

    def set(self, fid, status, elapsed=None, note=None):
        with self._open() as c:
            c.execute("""update tasks set status=?, elapsed_seconds=coalesce(?,elapsed_seconds),
                         note=coalesce(?,note), updated_at=datetime('now','localtime') where fid=?""",
                      (status, elapsed, note, fid))

    def known(self):
        with self._open() as c:
            return {r[0] for r in c.execute("select fid from tasks")}

    def with_status(self, status):
        with self._open() as c:
            return c.execute("select fid,digits,number,term from tasks where status=? order by updated_at",
                             (status,)).fetchall()


def prefix(fid, digits):
    return f"{fid}-cert{digits}"


def primo_matches(path, number):
    """証明書のNが対象の数と一致するか(取り違えの送信を防ぐ)。"""
    m = re.search(r"^N\s*=\s*(?:0x|\$)([0-9A-Fa-f]+)\s*$", path.read_text(), re.M)
    return bool(m) and int(m.group(1), 16) == int(number)


STUCK_STEPS = 30   # 1段階目でこの段数続けて数が減らなければ、詰まったとみなして打ち切る
STUCK_CHECK_SECONDS = 60


def stuck_size(log, offset):
    """今回の実行のログで、最後の STUCK_STEPS 段のあいだ数が小さくなっていなければ、今の大きさ(ビット)。でなければ None。

    CMの1段階目は、ある数で同じ段を延々と繰り返すことがある(2026-11-30、3205桁の数が37段目の
    8789ビットで止まり、12時間で3700段以上回った)。
    """
    with open(log, "rb") as f:
        f.seek(max(offset, os.path.getsize(log) - 200_000))
        sizes = re.findall(rb"^Size \[ *\d+\]: *(\d+) bits", f.read(), re.M)
    # 30段前より小さくなっていなければ詰まり(2026-11-30の例は、D=-12060955で同じ8789ビットの素数p, qの
    # 間を往復していた: F_p上の位数がq、F_q上の位数がp(4p=t^2+|D|v^2 なら 4q=(t-2)^2+|D|v^2 が自動的に成り立つ)。
    # ビット数が違う組でも捕まえられるよう、同じ値かではなく減り方で見る)
    if len(sizes) <= STUCK_STEPS:
        return None
    sizes = [int(x) for x in sizes]
    return sizes[-1] if min(sizes[-STUCK_STEPS:]) >= min(sizes[:-STUCK_STEPS]) else None   # 最小を更新していない


RARE_FILE = "rare.tsv"
RARE_HEADER = "記録日時\tfid\t桁数\t段\tNのビット数\t次の数のビット数\t余因数\t種類\n"


def rare_steps(pari_path):
    """PARI形式の証明書([[N, t, s, a4, [x, y]], ...])から、珍しい段を [(段, Nのビット, 次のビット, 余因数, 種類)] で返す。

    位数 N+1-t = s * q で、q が次の数。余因数 s=1 の段は、同じ判別式で q から N へ戻る段が必ず作れる
    (4N = t^2 + |D|v^2 なら 4q = (t-2)^2 + |D|v^2)ので、巡回の一歩手前になる。CM 0.4.4のMPI版は
    次の数が大きくなる段も許すので、実際に往復して止まらなくなることがある(2026-11-30)。
    """
    out = []
    for i, (n, t, s, _a4, _pt) in enumerate(ast.literal_eval(pathlib.Path(pari_path).read_text().strip())):
        q = (n + 1 - t) // s
        if q >= n:
            kind = "上り"
        elif s == 1:
            kind = "余因数1"
        elif q.bit_length() == n.bit_length():
            kind = "同ビット"
        else:
            continue
        out.append((i, n.bit_length(), q.bit_length(), s, kind))
    return out


def record_rare(fid, digits, rows, path=RARE_FILE):
    """珍しい段を rare.tsv に追記する。記録に失敗しても、証明の流れは止めない。"""
    if not rows:
        return
    try:
        new = not os.path.exists(path)
        with open(path, "a", encoding="utf-8") as f:
            if new:
                f.write(RARE_HEADER)
            now = time.strftime("%Y-%m-%d %H:%M:%S")
            for step, nb, qb, s, kind in rows:
                f.write(f"{now}\t{fid}\t{digits}\t{step}\t{nb}\t{qb}\t{s}\t{kind}\n")
        logger.info("fid %d: 珍しい段を%d件記録しました (%s)", fid, len(rows), ", ".join(sorted({r[4] for r in rows})))
    except OSError as e:
        logger.warning("珍しい段の記録に失敗: %s", e)


def scan_rare(path=RARE_FILE):
    """作業ディレクトリに残っているPARI形式の証明書を読んで、まだ記録していない分を rare.tsv に足す。"""
    done = set()
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            done = {line.split("\t")[1] for line in f if not line.startswith("記録日時")}
    certs = sorted(p for p in pathlib.Path(".").glob("*-cert*") if "." not in p.name)
    found = 0
    for p in certs:
        fid, digits = p.name.split("-cert")
        if fid in done:
            continue
        try:
            rows = rare_steps(p)
        except (ValueError, SyntaxError, OSError) as e:
            logger.warning("%s を読めませんでした: %s", p, e)
            continue
        record_rare(int(fid), int(digits), rows, path)
        found += len(rows)
    logger.info("証明書%d件を調べ、珍しい段を%d件記録しました", len(certs), found)


def check_passed(log, offset):
    """今回の実行で書かれたログに、ecpp-mpi -c の検証成功が記録されているか。"""
    with open(log, "rb") as f:
        f.seek(offset)
        results = re.findall(rb"^Time for ECPP check \((true|false)\)", f.read(), re.M)
    return bool(results) and results[-1] == b"true"


class Worker:
    def __init__(self, args, rpc, tasks):
        self.a, self.rpc, self.tasks = args, rpc, tasks
        self.child = None
        self.stop = False
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)

    def _on_signal(self, *_):
        # 計算を止めて終わる。状態はrunningのままなので、次の起動でチェックポイントから再開する
        self.stop = True
        if self.child and self.child.poll() is None:
            os.killpg(self.child.pid, signal.SIGTERM)

    def sleep(self, seconds):
        end = time.monotonic() + seconds
        while not self.stop and time.monotonic() < end:
            time.sleep(min(1.0, end - time.monotonic()) if end > time.monotonic() else 0)

    def pick(self):
        k, n = self.a.partition
        nums = self.rpc.call("primo_batch", {"digits": self.a.min_digits, "count": self.a.pool})["numbers"]
        known = self.tasks.known()
        mine = [x for x in nums if x["fid"] % n == k and x["fid"] not in known]
        logger.info("候補%d件のうち、担当(%d/%d)で未着手は%d件", len(nums), k, n, len(mine))
        if mine:
            # 桁数の小さいグループから順に片付ける(factordbを低い桁から掃除する)。
            # 後から低い桁のPRPが増えても、primo_batchは毎回小さい順に取り直すので自動でそちらを優先する。
            # 同じ桁数の中ではシャッフルして、他の証明者と同じ数にぶつかりにくくする
            lo = min(x["digits"] for x in mine)
            mine = [x for x in mine if x["digits"] == lo]
            logger.info("最小桁%dに絞り、未着手%d件から選びます", lo, len(mine))
        random.shuffle(mine)
        for x in mine[:10]:
            fid, number = x["fid"], str(int(x["hex"], 16))
            info = self.rpc.call("get_number", {"target": {"id": fid}, "detail": 1})
            if info.get("status") != "PRP":
                logger.info("fid %d は%sになっているので飛ばします", fid, info.get("status"))
                self.tasks.add(fid, x["digits"], number, x.get("term"), "skipped", f"status={info.get('status')}")
                continue
            if any(p.get("reservations") for p in info.get("projects") or []):
                logger.info("fid %d は予約の仕組みがある他のプロジェクトの数なので飛ばします: %s", fid, info["projects"])
                self.tasks.add(fid, x["digits"], number, x.get("term"), "skipped", "project reservations")
                continue
            if len(number) != x["digits"]:
                raise RuntimeError(f"fid {fid}: 桁数が合いません ({len(number)} != {x['digits']})")
            self.tasks.add(fid, x["digits"], number, x.get("term"), "running")
            return fid, x["digits"], number, x.get("term")
        return None

    def prove(self, fid, digits, number):
        name = prefix(fid, digits)
        for suffix in (".cert1", ".cert2"):      # 空のチェックポイントを渡すとCMは何もせず終わる
            p = pathlib.Path(name + suffix)
            if p.exists() and p.stat().st_size == 0:
                logger.warning("空のチェックポイント %s を消します", p)
                p.unlink()
        cmd = ["mpirun", "-np", str(self.a.cores), self.a.ecpp, "-c", "-g", "-t", "-f", name, "-n", number]
        if self.a.nice:
            cmd = ["nice", "-n", str(self.a.nice), *cmd]
        logger.info("ECPP開始: fid %d (%d桁、%dプロセス)", fid, digits, self.a.cores)
        start = time.time()
        with open(name + ".log", "ab") as log:
            offset = log.seek(0, os.SEEK_END)
            self.child = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                          start_new_session=True)
            if self.stop:
                os.killpg(self.child.pid, signal.SIGTERM)
            stuck, checked = None, time.monotonic()
            while (rc := self.child.poll()) is None:
                time.sleep(1)
                if self.stop or time.monotonic() - checked < STUCK_CHECK_SECONDS:
                    continue
                checked = time.monotonic()
                if stuck := stuck_size(name + ".log", offset):
                    logger.error("fid %d: 1段階目が%dビット付近で%d段のあいだ小さくならないので打ち切ります", fid, stuck, STUCK_STEPS)
                    os.killpg(self.child.pid, signal.SIGTERM)
                    rc = self.child.wait()
                    break
        elapsed = time.time() - start
        if stuck:
            # 再開しても同じ所で詰まるので、途中経過は作業ディレクトリから外す。調べられるよう stuck/<fid>/ に残す
            keep = pathlib.Path("stuck") / str(fid)
            keep.mkdir(parents=True, exist_ok=True)
            for suffix in (".cert1", ".cert2"):
                if pathlib.Path(name + suffix).exists():
                    shutil.move(name + suffix, keep / (name + suffix))
            shutil.copy2(name + ".log", keep / (name + ".log"))
            (keep / "N.txt").write_text(number + "\n")
            self.tasks.set(fid, "failed", elapsed, f"1段階目が{stuck}ビット付近で進まない(途中経過は{keep}/)")
            record_rare(fid, digits, [(-1, stuck, stuck, 0, "巡回の疑い(打ち切り)")])
            logger.error("fid %d: 途中経過を %s/ に残しました", fid, keep)
            return None
        if self.stop:
            logger.info("停止の指示で中断しました。次回、チェックポイントから再開します")
            return False
        cert = pathlib.Path(name + ".primo")
        if not cert.exists() or cert.stat().st_size == 0:
            logger.error("証明書 %s ができませんでした (rc=%d、%.0f秒)。%s.log を確認してください", cert, rc, elapsed, name)
            self.tasks.set(fid, "failed", elapsed, f"rc={rc}")
            return None
        if not check_passed(name + ".log", offset):
            self.tasks.set(fid, "failed", elapsed, f"-cの検証がtrueでない (rc={rc})")
            logger.error("%s は -c の検証を通っていません (rc=%d)。送信しません", cert, rc)
            return None
        if not primo_matches(cert, number):
            self.tasks.set(fid, "failed", elapsed, "証明書のNが一致しない")
            logger.error("%s のNが対象と一致しません。送信しません", cert)
            return None
        logger.info("証明書ができました: fid %d (%d桁、%.0f秒、%d バイト)", fid, digits, elapsed, cert.stat().st_size)
        self.tasks.set(fid, "proved", elapsed)
        try:
            record_rare(fid, digits, rare_steps(name))
        except (ValueError, SyntaxError, OSError) as e:
            logger.warning("fid %d: 証明書を読めず、珍しい段を調べられませんでした: %s", fid, e)
        for suffix in (".cert1", ".cert2"):      # 拡張子無し(PARI形式)はecpp-checkでの再検証用に残す
            pathlib.Path(name + suffix).unlink(missing_ok=True)
        return True

    def upload_pending(self):
        if not self.a.upload:
            return
        for fid, digits, number, _ in self.tasks.with_status("proved"):
            if self.stop:
                return
            cert = pathlib.Path(prefix(fid, digits) + ".primo")
            if not cert.exists() or not primo_matches(cert, number):
                self.tasks.set(fid, "failed", note="証明書が無い、またはNが一致しない")
                logger.error("fid %d: 送る証明書がありません", fid)
                continue
            try:
                res = self.rpc.call("upload_certificate", {"data": cert.read_text()}, auth=True, timeout=600)
            except (RpcError, requests.RequestException, ValueError) as e:
                # 状態はprovedのまま。次の周回でもう一度送る
                logger.error("fid %d: 送信できませんでした: %s", fid, e)
                continue
            if res.get("ok"):
                logger.info("送信しました: fid %d %s", fid, res)
                self.tasks.set(fid, "uploaded")
            else:
                logger.error("fid %d: サーバーが受け付けませんでした: %s", fid, res)

    def clean_running(self):
        """再開前に、着手中(running)の数が他で既に証明されていないか確認する。
        PRPでなくなっていたら途中計算を消して skipped にし、無駄な再計算を避ける。
        確認できないときは、安全側でそのまま再開する"""
        for fid, digits, _number, _term in self.tasks.with_status("running"):
            if self.stop:
                return
            try:
                info = self.rpc.call("get_number", {"target": {"id": fid}, "detail": 1})
            except (RpcError, requests.RequestException, ValueError) as e:
                logger.warning("fid %d: 再開前の状態確認ができませんでした。そのまま再開します: %s", fid, e)
                continue
            status = info.get("status")
            if status == "PRP" or not status:
                if not status:
                    logger.warning("fid %d: 再開前チェックで状態が不明でした。そのまま再開します", fid)
                continue
            logger.info("fid %d は%sになっていました。途中計算を片付けて飛ばします", fid, status)
            name = prefix(fid, digits)
            for suffix in (".cert1", ".cert2", ".primo", ".log", ""):
                pathlib.Path(name + suffix).unlink(missing_ok=True)
            self.tasks.set(fid, "skipped", note=f"再開前チェック: status={status}")

    def run(self):
        self.upload_pending()
        self.clean_running()
        failures = 0
        while not self.stop:
            running = self.tasks.with_status("running")
            task = running[0] if running else None
            if task:
                logger.info("中断していた計算を再開します: fid %d (%d桁)", task[0], task[1])
            else:
                try:
                    task = self.pick()
                except (RpcError, requests.RequestException, ValueError) as e:
                    logger.error("候補を取得できませんでした: %s", e)
                    self.sleep(300)
                    continue
                if task is None:
                    logger.warning("担当の候補がありません。10分待ちます")
                    self.sleep(600)
                    continue
            ok = self.prove(*task[:3])
            if self.stop:
                break
            self.upload_pending()
            failures = 0 if ok else failures + 1
            if failures >= 3:
                logger.error("3件続けて失敗したので止めます")
                return EXIT_REPEATED_FAILURE
            if self.a.once:
                return 0 if ok else 1
            self.sleep(10)
        return 0


def partition(s):
    m = re.fullmatch(r"(\d+)/(\d+)", s)
    if not m or not int(m[1]) < int(m[2]):
        raise argparse.ArgumentTypeError("K/N の形 (0 <= K < N) で指定してください。例: 0/2")
    return int(m[1]), int(m[2])


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--partition", type=partition, default=(0, 1), metavar="K/N", help="担当の分割 (既定 0/1 = 全部)")
    p.add_argument("--min-digits", type=int, default=DEFAULT_MIN_DIGITS)
    p.add_argument("--pool", type=int, default=DEFAULT_POOL, help=f"一度に取る候補の件数 (既定 {DEFAULT_POOL})")
    p.add_argument("--cores", type=int, default=DEFAULT_CORES, help=f"mpirunのプロセス数 (既定 {DEFAULT_CORES})")
    p.add_argument("--nice", type=int, default=0)
    p.add_argument("--ecpp", default=os.environ.get("ECPP_MPI", DEFAULT_ECPP))
    p.add_argument("--workdir", type=pathlib.Path, default=pathlib.Path("."), help="証明書・DB・ログの置き場所")
    p.add_argument("--no-upload", dest="upload", action="store_false", help="証明だけして送らない (後で送れる)")
    p.add_argument("--anonymous", action="store_true", help="トークン無しで送る")
    p.add_argument("--upload-only", action="store_true", help="未送信の証明書を送って終わる")
    p.add_argument("--scan-rare", action="store_true", help="残っている証明書の珍しい段を rare.tsv に記録して終わる")
    p.add_argument("--once", action="store_true", help="1件で終わる")
    p.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = p.parse_args()
    if args.cores < 1 or args.pool < 1:
        p.error("--cores と --pool は1以上を指定してください")
    if args.upload_only and not args.upload:
        p.error("--upload-only と --no-upload は同時に指定できません")
    args.workdir.mkdir(parents=True, exist_ok=True)
    os.chdir(args.workdir)
    logging.basicConfig(level=args.log_level, format="%(asctime)s [%(levelname)s] %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler("ecpp_task.log")])
    tmp = os.environ.get("CM_ECPP_TMPDIR")      # CMの前計算(類数・素数階乗)の置き場所。/tmpだと再起動で消える
    if tmp:
        os.makedirs(tmp, exist_ok=True)
    token = None
    if args.upload and not args.anonymous:
        try:
            token = TOKEN_FILE.read_text().strip()
        except OSError:
            pass
        if not token:
            p.error(f"トークンがありません: {TOKEN_FILE} (--no-upload か --anonymous も使えます)")
    tasks = Tasks("ecpp_tasks.db")
    worker = Worker(args, Rpc(token), tasks)
    if args.scan_rare:
        scan_rare()
        return 0
    if args.upload_only:
        worker.upload_pending()
        return 0
    return worker.run()


if __name__ == "__main__":
    sys.exit(main())
