#!/usr/bin/env python3
"""raw/ に書いた書類の書き込み記録（目録、manifest）。

後段（finance-dwh）は、どの日付のどの書類を取り込み済みかを判定するために、これまで
raw/{yyyy}/{mm}/{dd}/{edinet_code}/{docid}.json を毎回すべて開いていた。バックフィルの昇格で
JSONが約4.5万件に増え、HDDでは1回の全件走査に約20分かかるようになった（finance-dwh #114の
判定。小さなファイルを1件ずつ開くシークが支配的）。

そこで、raw/ へ書類を書いた時点で、その書類の1行（日付・edinet_code・docid・書いたファイル名・
メタデータJSONの中身そのまま）を月ごとのJSONLへ追記する。後段は月ごとのファイル（数十〜百数十個）
を順に読むだけで、全書類の一覧が得られる。

- 中身の解釈はしない。行の`meta`はメタデータJSONをそのまま写したもので、決算短信かREITか等の
  判定は後段が行う（レイク層の方針「解釈は後段」は変えない）。目録は「何をどこに書いたか」の記録。
- 置き場所: raw/ と同じ階層の manifest/（コンテナ内 /data/manifest）。
    manifest/raw-YYYY-MM.jsonl  … 日付ディレクトリの年月ごと。1行1書類、追記のみ。
    manifest/_built.json        … rebuild（全件走査での作り直し）が完了した印。後段はこれがあるとき
                                    だけ目録を信用する（無ければ従来どおり全件走査する）。
- 同じ書類（date, edinet_code, docid）の行が複数あれば、後の行が正。
- 追記と作り直しは manifest/.lock の flock で排他する（日次ジョブと手動の rebuild が重なっても
  行を失わない）。
- 目録と raw/ のずれ（手作業でのファイル削除・再取得、目録対応前のコードで書いた分など）は
  `verify` で検出し、`rebuild` で直す。

Usage（コンテナ内、DATA_DIR は raw/ を指す。既定 /data/raw）:
    python3 manifest.py verify     # 全件走査して目録と比べる。ずれがあれば終了コード1
    python3 manifest.py rebuild    # 全件走査で目録を作り直し、_built.json を書く
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import json
import os
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MANIFEST_VERSION = 1
BUILT_FILENAME = "_built.json"
LOCK_FILENAME = ".lock"
DEFAULT_DATA_DIR = "/data/raw"

Entry = dict[str, Any]
Key = tuple[str, str, str]


def manifest_dir_for(raw_dir: Path) -> Path:
    """raw_dir に対応する目録の置き場所。環境変数 MANIFEST_DIR があればそちら（テスト用）。"""
    override = os.environ.get("MANIFEST_DIR")
    return Path(override) if override else raw_dir.parent / "manifest"


def make_entry(date: str, edinet_code: str, docid: str, meta: dict[str, Any], files: Iterable[str]) -> Entry:
    """目録の1行。date は日付ディレクトリ（YYYY-MM-DD）、files はその書類として書いたファイル名。"""
    return {
        "v": MANIFEST_VERSION,
        "date": date,
        "edinet_code": edinet_code,
        "docid": docid,
        "files": sorted(set(files)),
        "meta": meta,
    }


def entry_key(entry: Entry) -> Key:
    return (str(entry["date"]), str(entry["edinet_code"]), str(entry["docid"]))


def _month_file(manifest_dir: Path, date: str) -> Path:
    return manifest_dir / f"raw-{date[:7]}.jsonl"


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _locked(manifest_dir: Path) -> Iterator[None]:
    manifest_dir.mkdir(parents=True, exist_ok=True)
    with open(manifest_dir / LOCK_FILENAME, "a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _dumps(entry: Entry) -> str:
    return json.dumps(entry, ensure_ascii=False, sort_keys=True)


def append_entries(manifest_dir: Path, entries: Iterable[Entry]) -> None:
    """entries を年月ごとのファイルへ追記し、fsyncする。"""
    by_month: dict[Path, list[Entry]] = {}
    for e in entries:
        by_month.setdefault(_month_file(manifest_dir, str(e["date"])), []).append(e)
    if not by_month:
        return
    with _locked(manifest_dir):
        created = False
        for path, items in by_month.items():
            created = created or not path.exists()
            with open(path, "a", encoding="utf-8") as f:
                f.write("".join(_dumps(e) + "\n" for e in items))
                f.flush()
                os.fsync(f.fileno())
        if created:
            _fsync_dir(manifest_dir)


def entries_in_company_dir(company_dir: Path, date: str) -> list[Entry]:
    """1つの <日付>/<edinet_code>/ にある書類の行（メタデータJSONがある書類だけ。JSONは各書類で
    最後に書く完了印なので、JSONが無い書類は書きかけとして数えない）。"""
    try:
        names = {p.name for p in company_dir.iterdir() if p.is_file()}
    except OSError:
        return []
    out: list[Entry] = []
    for name in sorted(names):
        if not name.endswith(".json"):
            continue
        try:
            meta = json.loads((company_dir / name).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(meta, dict):
            continue
        docid = name.removesuffix(".json")
        files = {name}
        if f"{docid}.pdf" in names:
            files.add(f"{docid}.pdf")
        ixbrl_url = meta.get("ixbrl_url")
        if isinstance(ixbrl_url, str) and ixbrl_url:
            ixbrl_name = ixbrl_url.rsplit("/", 1)[-1]
            if ixbrl_name in names:
                files.add(ixbrl_name)
        out.append(make_entry(date, company_dir.name, docid, meta, files))
    return out


def _numeric_dirs(path: Path) -> list[Path]:
    try:
        return sorted(p for p in path.iterdir() if p.is_dir() and p.name.isdigit())
    except OSError:
        return []


def scan(raw_dir: Path) -> list[Entry]:
    """raw/ を全件走査して目録の行を作る（HDDでは数十分かかりうる。日次では使わない）。"""
    out: list[Entry] = []
    for year in _numeric_dirs(raw_dir):
        if len(year.name) != 4:
            continue
        for month in _numeric_dirs(year):
            for day in _numeric_dirs(month):
                date = f"{year.name}-{month.name}-{day.name}"
                try:
                    company_dirs = sorted(p for p in day.iterdir() if p.is_dir())
                except OSError:
                    continue
                for company_dir in company_dirs:
                    out.extend(entries_in_company_dir(company_dir, date))
    return out


def read_manifest(manifest_dir: Path) -> dict[Key, Entry]:
    """目録を読む。同じ書類の行が複数あれば後の行が正。壊れた行（電源断で書きかけの最終行等）は飛ばす。"""
    out: dict[Key, Entry] = {}
    for path in sorted(manifest_dir.glob("raw-*.jsonl")):
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                    out[entry_key(e)] = e
                except (json.JSONDecodeError, KeyError, TypeError):
                    continue
    return out


def _comparable(entry: Entry) -> Entry:
    return {k: entry[k] for k in ("date", "edinet_code", "docid", "files", "meta")}


@dataclass
class Diff:
    missing: list[Key] = field(default_factory=list)  # raw/ にあって目録に無い
    extra: list[Key] = field(default_factory=list)  # 目録にあって raw/ に無い
    changed: list[Key] = field(default_factory=list)  # 両方にあるが中身（ファイル・メタデータ）が違う

    @property
    def ok(self) -> bool:
        return not (self.missing or self.extra or self.changed)


def diff(scanned: Iterable[Entry], recorded: dict[Key, Entry]) -> Diff:
    actual = {entry_key(e): e for e in scanned}
    d = Diff()
    d.missing = sorted(actual.keys() - recorded.keys())
    d.extra = sorted(recorded.keys() - actual.keys())
    d.changed = sorted(k for k in actual.keys() & recorded.keys() if _comparable(actual[k]) != _comparable(recorded[k]))
    return d


def verify(raw_dir: Path, manifest_dir: Path) -> Diff:
    return diff(scan(raw_dir), read_manifest(manifest_dir))


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.parent / (path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def rebuild(raw_dir: Path, manifest_dir: Path, now: datetime.datetime | None = None) -> int:
    """raw/ を全件走査して目録を作り直す。走査中は追記を待たせる（flock）。戻り値は行数。"""
    with _locked(manifest_dir):
        entries = scan(raw_dir)
        by_month: dict[str, list[Entry]] = {}
        for e in entries:
            by_month.setdefault(_month_file(manifest_dir, str(e["date"])).name, []).append(e)
        for name, items in sorted(by_month.items()):
            _write_atomic(manifest_dir / name, "".join(_dumps(e) + "\n" for e in items))
        for stale in manifest_dir.glob("raw-*.jsonl"):
            if stale.name not in by_month:
                stale.unlink()
        built = {
            "v": MANIFEST_VERSION,
            "built_at": (now or datetime.datetime.now(datetime.timezone.utc)).isoformat(),
            "entries": len(entries),
            "months": len(by_month),
        }
        _write_atomic(manifest_dir / BUILT_FILENAME, json.dumps(built, ensure_ascii=False) + "\n")
        _fsync_dir(manifest_dir)
    return len(entries)


def _print_keys(label: str, keys: list[Key], limit: int = 20) -> None:
    print(f"{label}: {len(keys)}件")
    for k in keys[:limit]:
        print(f"  {k[0]} {k[1]} {k[2]}")
    if len(keys) > limit:
        print(f"  ...ほか{len(keys) - limit}件")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["verify", "rebuild"])
    args = parser.parse_args(argv)

    raw_dir = Path(os.environ.get("DATA_DIR", DEFAULT_DATA_DIR))
    manifest_dir = manifest_dir_for(raw_dir)

    if args.command == "rebuild":
        n = rebuild(raw_dir, manifest_dir)
        print(f"目録を作り直しました: {n}件 → {manifest_dir}")
        return 0

    d = verify(raw_dir, manifest_dir)
    built = (manifest_dir / BUILT_FILENAME).exists()
    if not built:
        print(f"{BUILT_FILENAME} がありません（rebuild が未実行）。後段は目録を使わず全件走査します")
    _print_keys("raw/ にあって目録に無い", d.missing)
    _print_keys("目録にあって raw/ に無い", d.extra)
    _print_keys("中身が違う", d.changed)
    if d.ok and built:
        print("目録は raw/ と一致しています")
        return 0
    print("ずれがあります。`python3 manifest.py rebuild` で作り直せます")
    return 1


if __name__ == "__main__":
    sys.exit(main())
