"""Jarvis Setup (installer/): against a server on this computer that breaks off, lies and refuses. No internet, nothing real is installed."""
import hashlib
import http.server
import io
import json
import threading
import zipfile

import pytest

from installer import __main__ as command
from installer import engine

BODY = bytes(range(256)) * 20_000                      # 5 MB
sha = lambda b: hashlib.sha256(b).hexdigest()


class Host(http.server.BaseHTTPRequestHandler):
    files: dict = {}
    asked: list = []
    cut: list = []                                     # break off after so many bytes, one entry per request
    ranges = True

    def do_GET(self):
        name, r = self.path.strip("/"), self.headers.get("Range")
        Host.asked.append((name, r))
        if name not in Host.files:
            return self.send_error(404)
        data = Host.files[name]
        at = int(r[6:-1]) if r and Host.ranges else 0
        self.send_response(206 if at else 200)
        self.send_header("Content-Length", str(len(data) - at))
        self.end_headers()
        self.wfile.write(data[at:at + Host.cut.pop(0)] if Host.cut else data[at:])

    def log_message(self, *a):
        pass


@pytest.fixture
def web():
    Host.files, Host.asked, Host.cut, Host.ranges = {}, [], [], True
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Host)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_port}/"
    s.shutdown()


def entry(web, name, data, **more):
    Host.files[name] = data
    return {"name": name, "url": web + name, "size": len(data), "sha256": sha(data), **more}


def part(files, **more):
    return engine.Component(**{"id": "x", "name": "X", "required": True, "what": "", "without": "", "licence": "", "source": "", "to": "ml/x", "files": files,
                               "needs": [f["name"] for f in files if not f.get("unpack")], **more})


def packed(**files):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return b.getvalue()


never = lambda: False
quiet = lambda *a: None


def test_a_broken_connection_goes_on_where_it_stopped(web, tmp_path):
    f = entry(web, "a.bin", BODY)
    Host.cut = [2_000_000, 1_000_000]
    got = engine.fetch(f, tmp_path, quiet, never, wait=0)
    assert got.read_bytes() == BODY and [r for _, r in Host.asked] == [None, "bytes=2000000-", "bytes=3000000-"]


def test_it_goes_on_after_a_restart_and_when_the_server_cannot_resume(web, tmp_path):
    f = entry(web, "a.bin", BODY)
    (tmp_path / "a.bin.partial").write_bytes(BODY[:1_234_567])
    Host.ranges = False
    assert engine.fetch(f, tmp_path, quiet, never, wait=0).read_bytes() == BODY and Host.asked == [("a.bin", "bytes=1234567-")]
    engine.fetch(f, tmp_path, quiet, never)
    assert len(Host.asked) == 1                                       # there and right: not downloaded again


def test_a_wrong_file_is_never_used(web, tmp_path):
    f = entry(web, "a.bin", BODY)
    Host.files["a.bin"] = BODY[:-1] + b"!"
    with pytest.raises(engine.Problem, match="wrong checksum"):
        engine.fetch(f, tmp_path, quiet, never, wait=0)
    assert not list(tmp_path.iterdir()) and len(Host.asked) == 2      # once more from the start, then given up


def test_damaged_remains_of_an_earlier_download_are_replaced(web, tmp_path):
    f = entry(web, "a.bin", BODY)
    (tmp_path / "a.bin.partial").write_bytes(b"x" * 1000)
    assert engine.fetch(f, tmp_path, quiet, never, wait=0).read_bytes() == BODY


def test_a_missing_file_and_a_dead_server_are_told(web, tmp_path):
    with pytest.raises(engine.Problem, match="answered 404"):
        engine.fetch({"name": "b", "url": web + "b", "size": 3, "sha256": "0"}, tmp_path, quiet, never, wait=0)
    with pytest.raises(engine.Problem, match="connection failed"):
        engine.fetch({"name": "b", "url": "http://127.0.0.1:9/b", "size": 3, "sha256": "0"}, tmp_path, quiet, never, wait=0)
    with pytest.raises(engine.Problem, match="only https"):
        engine.fetch({"name": "b", "url": "http://example.com/b", "size": 3, "sha256": "0"}, tmp_path, quiet, never)


def test_more_data_than_expected_is_not_kept(web, tmp_path):
    f = {**entry(web, "a.bin", BODY), "size": 1000}
    with pytest.raises(engine.Problem):
        engine.fetch(f, tmp_path, quiet, never, wait=0)
    assert sum(p.stat().st_size for p in tmp_path.iterdir()) <= 1000


def test_stopping_keeps_what_has_arrived(web, tmp_path):
    f, seen = entry(web, "a.bin", BODY), []
    with pytest.raises(engine.Cancelled):
        engine.fetch(f, tmp_path, lambda w, d, o: seen.append(d), lambda: len(seen) >= 2)
    assert (tmp_path / "a.bin.partial").stat().st_size == seen[-1] > 0
    assert engine.fetch(f, tmp_path, quiet, never).read_bytes() == BODY


def test_only_the_wanted_files_come_out_of_an_archive_and_none_leaves_the_folder(web, tmp_path):
    z = packed(**{"build/bin/run.exe": b"run", "../../evil.dll": b"e", "C:/x/abs.dll": b"a", "other.exe": b"o", "LICENSE-a": b"l"})
    c = part([entry(web, "a.zip", z, unpack=["*.dll", "run.exe", "LICENSE*"])], needs=["run.exe"])
    engine.install(tmp_path, c)
    assert sorted(p.name for p in (tmp_path / "ml/x").iterdir()) == ["LICENSE-a", "abs.dll", "evil.dll", "run.exe"]
    assert not list((tmp_path / "ml/downloads").iterdir()) and not list(tmp_path.parent.glob("evil*")) and not engine.absent(tmp_path, c)


def test_a_file_in_parts_is_joined_and_checked_as_a_whole(web, tmp_path):
    parts = [entry(web, "m.part1", BODY[:3_000_000]), entry(web, "m.part2", BODY[3_000_000:])]
    whole = {"name": "m.gguf", "size": len(BODY), "sha256": sha(BODY)}
    c = part(parts, parts_of=whole, needs=["m.gguf"])
    assert engine.absent(tmp_path, c)
    engine.install(tmp_path, c)
    assert (tmp_path / "ml/x/m.gguf").read_bytes() == BODY and not engine.absent(tmp_path, c) and not list((tmp_path / "ml/downloads").iterdir())
    with pytest.raises(engine.Problem, match="after joining"):
        engine.install(tmp_path, part(parts, parts_of={**whole, "name": "n.gguf", "sha256": "0" * 64}, needs=["n.gguf"]))
    assert [p.name for p in (tmp_path / "ml/x").iterdir()] == ["m.gguf"]


def test_damage_is_found_and_repaired(web, tmp_path):
    c = part([entry(web, "a.bin", BODY), entry(web, "b.bin", b"small")])
    engine.install(tmp_path, c)
    assert engine.damaged(tmp_path) == []
    (tmp_path / "ml/x/b.bin").write_bytes(b"SMALL")
    assert engine.damaged(tmp_path) == ["ml/x/b.bin"] and engine.owner_of(tmp_path, "ml/x/b.bin") == ["x"] and not engine.absent(tmp_path, c)
    (tmp_path / "ml/x/a.bin").write_bytes(b"short")
    assert engine.absent(tmp_path, c) == [str((tmp_path / "ml/x/a.bin").relative_to(tmp_path))]
    engine.install(tmp_path, c)
    assert engine.damaged(tmp_path) == []


def test_a_component_that_replaces_files_of_another_is_no_damage(web, tmp_path):
    a = part([entry(web, "a.zip", packed(**{"x.dll": b"one"}), unpack=["*.dll"])], needs=["x.dll"])
    b = part([entry(web, "b.zip", packed(**{"x.dll": b"two!"}), unpack=["*.dll"])], needs=["x.dll"], id="y")
    engine.install(tmp_path, a), engine.install(tmp_path, b)
    assert engine.damaged(tmp_path) == [] and engine.owner_of(tmp_path, "ml/x/x.dll") == ["x", "y"]


def test_the_program_never_touches_the_users_data(tmp_path):
    good, bad = tmp_path / "p.zip", tmp_path / "q.zip"
    good.write_bytes(packed(**{"Jarvis.exe": b"new", "docs/a.md": b"d"}))
    root = tmp_path / "Jarvis"
    (root / "data").mkdir(parents=True), (root / "data/memory.db").write_bytes(b"mine"), (root / "Jarvis.exe").write_bytes(b"old")
    engine.place_program(root, good)
    assert (root / "Jarvis.exe").read_bytes() == b"new" and (root / "data/memory.db").read_bytes() == b"mine" and (root / "docs/a.md").is_file()
    for name in ("data/memory.db", "../out.txt", "/abs.txt", "C:/abs.txt"):
        bad.write_bytes(packed(**{name: b"x"}))
        with pytest.raises(engine.Problem):
            engine.place_program(root, bad)
    assert (root / "data/memory.db").read_bytes() == b"mine" and not (tmp_path / "out.txt").exists()


def test_the_list_of_components_is_sound():
    parts = engine.load()
    ids = [c.id for c in parts]
    assert {c.id for c in parts if c.required} == {"vcruntime", "engine", "model"} and len(set(ids)) == len(ids)
    for c in parts:
        assert c.what and c.without and c.licence and c.source.startswith("https://") and set(c.after) <= set(ids[:ids.index(c.id)])
        for f in c.files:
            assert f["url"].startswith(("https://", "{release}/")) and f["size"] > 0 and (len(f.get("sha256", "")) == 64 or f.get("signer") or "{part" in f["sha256"])
            assert "/resolve/main/" not in f["url"]                   # a fixed revision: the checksum stays right
        if c.parts_of:
            assert sum(f["size"] for f in c.files) == c.parts_of["size"]


def test_space_counts_what_is_kept_and_the_largest_archive(web, tmp_path):
    a = part([{"name": "a.zip", "size": 100, "unpack": ["*"]}, {"name": "b", "size": 50}], unpacked=300)
    assert engine.space_needed(tmp_path, [a]) == 300 + 50 + 100
    assert engine.space_free(tmp_path / "not" / "there") > 0


def test_without_a_yes_nothing_is_downloaded(web, tmp_path, monkeypatch, capsys):
    f = entry(web, "a.bin", BODY)
    monkeypatch.setattr(engine, "load", lambda path=None: [part([f]), part([entry(web, "o.bin", b"o")], id="o", required=False)])
    monkeypatch.setattr(engine, "try_model", lambda *a, **k: "")
    monkeypatch.setattr("sys.argv", ["setup", "--folder", str(tmp_path), "--list"])
    assert command.main() == 0 and not Host.asked and "missing  required" in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["setup", "--folder", str(tmp_path), "--yes"])
    assert command.main() == 0 and [n for n, _ in Host.asked] == ["a.bin"]            # the optional one was not asked for
    monkeypatch.setattr("sys.argv", ["setup", "--folder", str(tmp_path), "--yes", "--install", "o"])
    assert command.main() == 0 and [n for n, _ in Host.asked] == ["a.bin", "o.bin"]
    (tmp_path / "ml/x/a.bin").write_bytes(b"?" * len(BODY))
    monkeypatch.setattr("sys.argv", ["setup", "--folder", str(tmp_path), "--check"])
    assert command.main() == 1 and len(Host.asked) == 2
    monkeypatch.setattr("sys.argv", ["setup", "--folder", str(tmp_path), "--check", "--yes"])
    assert command.main() == 0 and engine.damaged(tmp_path) == []


def test_too_little_space_stops_before_the_download(web, tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "load", lambda path=None: [part([entry(web, "a.bin", BODY)])])
    monkeypatch.setattr(engine, "space_free", lambda root: 1000)
    monkeypatch.setattr("sys.argv", ["setup", "--folder", str(tmp_path), "--yes"])
    assert command.main() == 1 and not Host.asked


def test_the_record_names_licence_and_source(web, tmp_path):
    engine.install(tmp_path, part([entry(web, "a.bin", b"abc")], licence="MIT", source="https://x"))
    r = json.loads((tmp_path / engine.RECORD).read_text())["x"]
    assert r["licence"] == "MIT" and r["source"] == "https://x" and r["files"]["ml/x/a.bin"] == {"size": 3, "sha256": sha(b"abc")}
