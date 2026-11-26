#!/usr/bin/env python3
"""factordbの数の並び(既定 2^x*21181+1)の未分解部分を、指数の小さい順にyafuで分解して報告する。

factordb-factor.py (ランダムな合成数のSIQS) の、yafu出力の解析・検証・RPCを使い回す。
  1. fdb family で一覧を取り、残りが C (合成数) の最小の指数を選ぶ (着手前に最新の状態を確認)
  2. yafu で ECM の前処理をしてから、SNFS (難易度から見たGNFS換算) と残りの桁数の小さい方を選ぶ。
     SNFS は snfs(式, 残り) で式を明示する (残りだけを渡すと yafu は k*2^n+1 の形に気づかず GNFS になる)
  3. 積と素数性を検証して factored にする
  4. --upload-flag のファイルがあるときだけ factordb に報告する (無い間は factored のまま溜める)

順番: 中断中の数 → 未着手の数にECMの前処理だけ (割れれば報告、部分的な因数も報告して pretested に)
→ pretested の数を指数の小さい順に SNFS/GNFS。ECMで済む数が先に片付き、重い数が見えやすくなる。

SIGTERM/SIGINT で止めると、次の起動で yafu が nfs.dat から続ける (-R)。ECMの前処理はやり直す。
終了コード: 0 範囲を終えた / 3 2件続けて失敗した
"""
import argparse
import ast
import importlib.util
import json
import logging
import math
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import time

_spec = importlib.util.spec_from_file_location("ff", pathlib.Path(__file__).resolve().with_name("factordb-factor.py"))
ff = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ff)

logger = logging.getLogger("factordb-family")
EXIT_REPEATED_FAILURE = 3
FACTOR_LINE = re.compile(r"^(P|PRP|C)(\d+) = (\d+)\s*$")


def evaluate(expr):
    """整数と + - * ^ だけの式を評価する。"""
    ops = {ast.Add: int.__add__, ast.Sub: int.__sub__, ast.Mult: int.__mul__, ast.Pow: int.__pow__}

    def go(e):
        if isinstance(e, ast.Constant) and isinstance(e.value, int):
            return e.value
        if isinstance(e, ast.BinOp) and type(e.op) in ops:
            return ops[type(e.op)](go(e.left), go(e.right))
        raise ValueError(f"扱えない式: {expr}")
    return go(ast.parse(expr.replace("^", "**"), mode="eval").body)


def parse(text):
    """最後の "***factors found***" 以降の "P36 = ..." を集める。"""
    lines = [x.strip() for x in text.replace("\r", "\n").split("\n")]
    start = max((i for i, x in enumerate(lines) if "***factors found***" in x), default=None)
    if start is None:
        return []
    return [("C" if m[1] == "C" else "P", int(m[3])) for m in map(FACTOR_LINE.match, lines[start:]) if m]


def sieve_side(wd):
    """再開するとき、途中までふるった側 (-r 有理 / -a 代数) を yafu に明示する。

    明示しないと、SNFS の再開で側が入れ替わって失敗することがある。
    """
    p = wd / "nfs.dat.ranges"
    if not p.exists():
        return []
    sides = [line[0] for line in p.read_text().splitlines() if line[:2] in ("r,", "a,")]
    return ["-" + max(set(sides), key=sides.count)] if sides else []


class Runner:
    def __init__(self, a):
        self.a, self.child, self.stop = a, None, False
        signal.signal(signal.SIGTERM, self._sig)
        signal.signal(signal.SIGINT, self._sig)

    def _sig(self, *_):
        self.stop = True
        if self.child and self.child.poll() is None:
            self.child.send_signal(signal.SIGINT)   # yafuは関係式を保存して終わる

    def sleep(self, s):
        end = time.monotonic() + s
        while not self.stop and time.monotonic() < end:
            time.sleep(1)

    def family(self):
        out, start = [], self.a.start
        while start <= self.a.end:
            limit = min(1000, self.a.end - start + 1)
            r = subprocess.run([self.a.fdb, "family", self.a.expr, "--start", str(start), "--limit", str(limit),
                                "--factors", "--compact"], capture_output=True, text=True, timeout=300)
            if r.returncode:
                raise RuntimeError(f"fdb family が失敗: {r.stderr.strip()[:200]}")
            for i, m in enumerate(json.loads(r.stdout)["members"]):
                comp = [f for f in m.get("factors") or [] if f["status"] == "C"]
                if len(comp) == 1 and comp[0]["exponent"] == 1 and comp[0].get("fid"):
                    out.append((start + i, int(comp[0]["fid"]), comp[0]["digits"]))
            start += limit
            time.sleep(1)
        return out

    def known_x(self):
        with ff._db(self.a.db) as c:
            return {int(m[1]) for (note,) in c.execute("select note from tasks where note like '%x=%'")
                    for m in [re.search(r"x=(\d+)", note)] if m}

    def pick(self):
        # 部分的な因数を報告すると残りに新しいidが付くので、idだけでなく指数でも重複を避ける
        known, xs = ff.known_fids(self.a.db), self.known_x()
        for x, fid, _ in self.family():
            if fid in known or x in xs:
                continue
            n = ff.usable_number(fid)
            time.sleep(1)
            if n:
                return x, fid, n
        return None

    def prepare(self, wd):
        wd.mkdir(parents=True, exist_ok=True)
        base = pathlib.Path(self.a.yafu).resolve().parent
        ini = (base / "yafu.ini").read_text().splitlines()
        ini = [f"ggnfs_dir={(base / l.split('=', 1)[1]).resolve()}/" if l.startswith("ggnfs_dir=") else l for l in ini]
        (wd / "yafu.ini").write_text("\n".join(ini) + "\n")

    def yafu(self, wd, expr, *flags):
        """式を1つ実行して、その回の出力から因子を取り出す。"""
        with open(wd / "yafu.out", "ab") as lf:
            offset = lf.seek(0, os.SEEK_END)
            self.child = subprocess.Popen(["nice", "-n", str(self.a.nice), self.a.yafu, "-v", "-R", "-threads",
                                           str(self.a.threads), *flags], cwd=wd, stdin=subprocess.PIPE, stdout=lf,
                                          stderr=subprocess.STDOUT, start_new_session=True)
            self.child.stdin.write(f"{expr}\n".encode())
            self.child.stdin.close()
            while self.child.poll() is None:
                if self.stop:
                    try:
                        self.child.wait(timeout=100)
                    except subprocess.TimeoutExpired:
                        os.killpg(self.child.pid, signal.SIGKILL)
                        self.child.wait()
                    break
                time.sleep(1)
        with open(wd / "yafu.out", "rb") as f:
            f.seek(offset)
            return parse(f.read().decode(errors="replace"))

    def factor(self, wd, n, x, ecm_only=False):
        """[(種類, 値), ...]。止められたら空。ecm_only なら前処理だけで、割れ残りは ("C", 値) で返す。"""
        self.prepare(wd)
        expr = self.a.expr.replace("x", str(x))
        eq = 0.56 * math.log10(evaluate(expr)) + 30     # SNFSの難易度のGNFS換算
        state = wd / "pretest.json"
        if not state.exists():
            if evaluate(expr) % n:
                raise RuntimeError(f"{expr} は残り {n} で割り切れません")
            depth = round(4 / 13 * min(eq, len(str(n))))
            logger.info("ECMの前処理: t%d (SNFSのGNFS換算 %.0f、残り %d桁)", depth, eq, len(str(n)))
            facs = self.yafu(wd, f"factor({n})", "-pretest", str(depth))
            if self.stop:
                return []
            prod = 1
            for _, v in facs:
                prod *= v
            if prod != n:
                return []
            state.write_text(json.dumps([[k, str(v)] for k, v in facs]))
            (wd / "nfs.job").unlink(missing_ok=True)
        if ecm_only:
            return [(k, int(v)) for k, v in json.loads(state.read_text())]
        out = []
        for k, v in [(k, int(v)) for k, v in json.loads(state.read_text())]:
            if k == "P":
                out.append((k, v))
                continue
            digits = len(str(v))
            if eq < digits and digits > 95:
                logger.info("SNFS: 残り%d桁 (GNFS換算 %.0f)", digits, eq)
                facs = self.yafu(wd, f"snfs({expr},{v})", *sieve_side(wd))
            else:
                logger.info("GNFS/SIQS: 残り%d桁", digits)
                facs = self.yafu(wd, f"factor({v})", "-noecm", *sieve_side(wd))
            if self.stop:
                return []
            prod = 1
            for _, w in facs:
                prod *= w
            if prod != v:
                logger.error("yafuの出力から %d桁 の数を復元できません", digits)
                return []
            out += facs
        return out

    def report_partial(self, serial, fid, facs):
        """前処理で見つかった素因数だけを報告する (残りは合成数のまま)。"""
        if not os.path.exists(self.a.upload_flag):
            return
        ps = [str(v) for k, v in facs if k == "P"]
        token = ff.load_token(self.a.token_file)
        try:
            res = ff.rpc("report_factors", {"target": {"id": fid}, "factors": ps,
                                            "credit": token is not None and not self.a.no_credit}, token=token)
            logger.info("連番%d: 部分的な因数を報告: status=%s credited=%s", serial, res.get("status"), res.get("credited"))
        except Exception as e:      # 後でFFを報告すれば同じ因数も入るので、失敗しても続ける
            logger.error("連番%d: 部分的な因数を報告できませんでした: %s", serial, e)

    def report_pending(self):
        if not os.path.exists(self.a.upload_flag):
            return
        for task in ff.get_tasks(self.a.db, "factored"):
            if self.stop:
                return
            try:
                ff.report_task(self.a.db, task, self.a)
            except Exception as e:      # 通信の失敗などはfactoredのまま残し、次の周回で送り直す
                logger.error("連番%d: 報告できませんでした: %s", task["serial_num"], e)

    def run(self):
        while self.a.wait_unit and not self.stop and subprocess.run(
                ["systemctl", "--user", "is-active", "-q", self.a.wait_unit]).returncode == 0:
            self.sleep(30)
        if self.stop:
            return 0
        if self.a.stop_unit:
            logger.info("%s を止めます", self.a.stop_unit)
            subprocess.run(["systemctl", "--user", "disable", "--now", self.a.stop_unit], check=False)
        failures = 0
        while not self.stop:
            self.report_pending()
            running = ff.get_tasks(self.a.db, "running")
            ecm_only = False
            if running:
                t = running[0]
                serial, fid, n = t["serial_num"], t["fid"], int(t["n"])
                x = int(re.search(r"x=(\d+)", t["note"])[1])
                # 前処理の途中で止めたもの(pretest.jsonが無い)は、前処理だけで止める
                ecm_only = self.a.ecm_first and not (pathlib.Path(self.a.workdir) / f"{serial}-{fid}" / "pretest.json").exists()
                logger.info("中断していた分解を再開します: 連番%d (fid %d、%d桁)", serial, fid, t["digits"])
            else:
                try:
                    p = self.pick()
                except Exception as e:
                    logger.error("一覧を取得できませんでした: %s。5分待ちます", e)
                    self.sleep(300)
                    continue
                pre = sorted(ff.get_tasks(self.a.db, "pretested"), key=lambda t: int(re.search(r"x=(\d+)", t["note"])[1]))
                if p is None and pre:
                    t = pre[0]
                    serial, fid, n = t["serial_num"], t["fid"], int(t["n"])
                    x = int(re.search(r"x=(\d+)", t["note"])[1])
                    ff.update_task(self.a.db, serial, "running")
                    logger.info("本処理: x=%d fid %d (%d桁) 連番%d", x, fid, t["digits"], serial)
                    p = False
                if p is None:
                    logger.info("範囲 %d〜%d に未着手の合成数がありません。終わります", self.a.start, self.a.end)
                    self.report_pending()
                    if self.a.done_flag:
                        pathlib.Path(self.a.done_flag).touch()
                    return 0
                if p:
                    x, fid, n = p
                    serial = ff.new_task(self.a.db, fid, n, len(str(n)))
                    ff.update_task(self.a.db, serial, "running", note=f"x={x}")
                    ecm_only = self.a.ecm_first
                    logger.info("着手%s: x=%d fid %d (%d桁) 連番%d", "(ECMだけ)" if ecm_only else "", x, fid,
                                len(str(n)), serial)
            wd = pathlib.Path(self.a.workdir) / f"{serial}-{fid}"
            start = time.time()
            try:
                facs = self.factor(wd, n, x, ecm_only)
            except RuntimeError as e:
                logger.error("%s", e)
                facs = []
            if self.stop:
                logger.info("停止の指示で中断しました。次回、続きから再開します")
                break
            elapsed = time.time() - start
            if ecm_only and facs and any(k == "C" for k, _ in facs):
                ff.update_task(self.a.db, serial, "pretested", elapsed=elapsed)
                rest = max(len(str(v)) for k, v in facs if k == "C")
                logger.info("ECMで割れ残り: 連番%d x=%d %s (%.0f秒)", serial, x,
                            " × ".join(f"{k}{len(str(v))}" for k, v in facs), elapsed)
                if any(k == "P" for k, _ in facs):
                    self.report_partial(serial, fid, facs)
                continue
            if not facs or any(k == "C" for k, _ in facs) or not ff.verify(n, facs):
                ff.update_task(self.a.db, serial, "failed", elapsed=elapsed, note="yafuの結果が不完全")
                logger.error("連番%d: 分解に失敗しました。%s/yafu.out を確認", serial, wd)
                failures += 1
                if failures >= 2:
                    return EXIT_REPEATED_FAILURE
                continue
            failures = 0
            ff.update_task(self.a.db, serial, "factored", factors=ff.encode_factors(facs), elapsed=elapsed)
            logger.info("分解: 連番%d %s (%.0f秒)", serial, " × ".join(f"P{len(str(v))}" for _, v in facs), elapsed)
            for f in ("nfs.dat", "nfs.dat.cyc", "nfs.dat.mat", "nfs.dat.mat.chk", "nfs.dat.lp", "nfs.dat.p", "nfs.dat.br",
                      "nfs.dat.d", "rels.add"):
                (wd / f).unlink(missing_ok=True)
            if self.a.once:
                break
        self.report_pending()
        return 0


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--expr", default="2^x*21181+1")
    p.add_argument("--start", type=int, required=True)
    p.add_argument("--end", type=int, required=True)
    p.add_argument("--yafu", required=True)
    p.add_argument("--fdb", default=shutil.which("fdb") or "fdb")
    p.add_argument("--threads", type=int, default=16)
    p.add_argument("--nice", type=int, default=5)
    p.add_argument("--workdir", required=True)
    p.add_argument("--upload-flag", required=True, help="このファイルがある間だけfactordbに報告する")
    p.add_argument("--wait-unit", help="このsystemd userユニットが終わるまで待ってから始める")
    p.add_argument("--stop-unit", help="始めるときにdisable --nowするユニット")
    p.add_argument("--done-flag", help="範囲を終えたときに作るファイル")
    p.add_argument("--no-ecm-first", dest="ecm_first", action="store_false",
                   help="未着手の数を1件ずつ最後まで分解する (既定は全部にECMをかけてからSNFS)")
    p.add_argument("--once", action="store_true")
    p.add_argument("--no-credit", action="store_true")
    p.add_argument("--token-file")
    a = p.parse_args()
    a.workdir = os.path.abspath(os.path.expanduser(a.workdir))
    a.yafu = os.path.abspath(os.path.expanduser(a.yafu))
    a.upload_flag = os.path.expanduser(a.upload_flag)
    a.upload = True         # report_taskの引数。送るかどうかはupload_flagで決める
    os.makedirs(a.workdir, exist_ok=True)
    a.db = os.path.join(a.workdir, "tasks.db")
    ff.init_db(a.db)
    logging.basicConfig(level="INFO", format="%(asctime)s [%(levelname)s] %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler(os.path.join(a.workdir, "task.log"))])
    return Runner(a).run()


if __name__ == "__main__":
    sys.exit(main())
