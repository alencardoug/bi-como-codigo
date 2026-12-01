"""The package gate of stage 2.2b (docs/package_gate.md), on fixtures, with no
network: every mutation of §9 stopped by its check, the honest controls
accepted, and the edges of each check. `release.verify` is the function the
publishing workflow runs; Hosting's API and the live site are stand-ins."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import pathlib
import secrets
import shutil
import sys
from decimal import Decimal

import pytest

from bi_como_codigo import contract as c, envelope as e, release as r

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
import site_fixture as sf  # noqa: E402


@pytest.fixture
def repo(tmp_path: pathlib.Path, invented_package: pathlib.Path) -> pathlib.Path:
    for name in ("release", "site"):
        shutil.copytree(ROOT / name, tmp_path / name, ignore=shutil.ignore_patterns("node_modules", "package"))
    shutil.copytree(invented_package, tmp_path / "site" / "package")
    return tmp_path


@pytest.fixture(scope="module", autouse=True)
def _memoized_kek():
    """PBKDF2 at 600,000 iterations is a pure function of (password, salt,
    iterations): memoized, since `verify` derives a key per report and the
    package holds 16 since stage 2.4's migration (N109)."""
    import functools

    original = e.derive_kek
    e.derive_kek = functools.cache(original)
    yield
    e.derive_kek = original


def no_live():
    return r.NO_LIVE


# --- the columns a mutation uses, read from the contract: the fixture is the 16 reports' shapes ---


def _report(rid: str = "P01") -> c.Report:
    return c.load(ROOT)[0].reports[rid]


def _index(rid: str, predicate) -> int:
    return next(i for i, col in enumerate(_report(rid).columns) if predicate(col))


def text_at(rid: str = "P01") -> int:
    return _index(rid, lambda col: col.type == "VARCHAR")


def decimal_at(rid: str = "P01") -> int:
    """The first decimal that is summed and never null."""
    return _index(rid, lambda col: col.decimal is not None and not col.nullable and col.name in _report(rid).sums)


def integer_at(rid: str = "P01") -> int:
    """The first integer out of the grain: the fixture starts them at 12000."""
    return _index(rid, lambda col: col.type in ("INTEGER", "BIGINT") and col.name not in _report(rid).grain)


def name_at(rid: str, i: int) -> str:
    return _report(rid).columns[i].name


def replaced(row: tuple, i: int, value) -> tuple:
    return tuple(value if j == i else v for j, v in enumerate(row))


def contract(repo) -> c.Contract:
    return c.load(repo)[0]


def rows(report: str) -> list[tuple]:
    return [tuple(row) for row in sf.ROWS[report]]


def payload(repo, report: str, data: list[tuple] | None = None, types=None, totals=None, parquet=None):
    k = contract(repo)
    data = rows(report) if data is None else data
    spec = k.reports[report]
    return (totals if totals is not None else sf.totals(k, spec, data),
            parquet if parquet is not None else sf.parquet(spec, data, types))


def payloads(repo, **changed) -> dict[str, tuple[bytes, bytes]]:
    out = {rid: payload(repo, rid) for rid in contract(repo).reports}
    out.update(changed)
    return out


def seal(repo, payloads_, *, declared=None, package_id=None, salts=None, deks=None, ivs=None):
    """A package sealed with `seal_report`, every input choosable, written into
    the repository's site/package/. Returns (manifest bytes, envelopes)."""
    declared = declared or r.profiles(repo)
    package_id = package_id or secrets.token_bytes(16)
    salts = salts or {p.id: secrets.token_bytes(16) for p in declared}
    keks = {p.id: e.derive_kek(p.password, salts[p.id], e.ITERATIONS) for p in declared}
    files = {}
    for rid in sorted(payloads_):
        slots = [e.SlotInput(p.id, salts[p.id], e.ITERATIONS, keks[p.id]) for p in declared if rid in p.reports]
        dek = (deks or {}).get(rid) or secrets.token_bytes(32)
        iv = (ivs or {}).get(rid) or secrets.token_bytes(12)
        envelope = e.seal_report(package_id, rid, slots, dek, iv, e.build_payload(*payloads_[rid]))
        files[e.file_name(rid, envelope)] = envelope
    manifest = e._manifest_bytes(package_id, declared, salts, files)
    write(repo, manifest, files)
    return manifest, files


def write(repo, manifest: bytes, files: dict[str, bytes]) -> None:
    package = repo / "site" / "package"
    shutil.rmtree(package)
    package.mkdir()
    (package / "manifest.json").write_bytes(manifest)
    for name, data in files.items():
        (package / name).write_bytes(data)


def committed(repo) -> tuple[bytes, dict[str, bytes]]:
    package = repo / "site" / "package"
    return (package / "manifest.json").read_bytes(), {p.name: p.read_bytes() for p in package.glob("*.bice")}


def verify(repo, live=no_live):
    deploy = repo / "deploy"
    if deploy.exists():
        shutil.rmtree(deploy)
    r.build(repo, deploy)
    return r.verify(repo, deploy, live=live)


def refused(repo, code: str, live=no_live, where: str | None = None):
    with pytest.raises(r.Refused) as refusal:
        verify(repo, live)
    assert code in str(refusal.value), str(refusal.value)
    if where:
        assert where in str(refusal.value)
    return str(refusal.value)


# --- the controls -------------------------------------------------------------------


def test_the_committed_package_passes(tmp_path):
    deploy = tmp_path / "deploy"
    r.build(ROOT, deploy)
    body = r.verify(ROOT, deploy, live=no_live)
    assert body["live"] == "none" and body["checked_at"].endswith("Z")


def test_a_fresh_package_against_live_passes(repo):
    live = committed(repo)
    seal(repo, payloads(repo))
    body = verify(repo, live=lambda: live)
    assert body["live"] == sorted(f"package/{name}" for name in live[1])


def test_the_live_package_unchanged_passes(repo):
    live = committed(repo)
    assert verify(repo, live=lambda: live)["live"] == sorted(f"package/{name}" for name in live[1])


# --- MUT-01 to 07d: the package and the inspection ------------------------------------------


def test_mut01_a_tampered_digest_after_the_name_prefix(repo):
    path = repo / "site" / "package" / "manifest.json"
    data = json.loads(path.read_text())
    sha = data["reports"][0]["sha256"]
    data["reports"][0]["sha256"] = sha[:20] + ("0" if sha[20] != "0" else "1") + sha[21:]
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    refused(repo, "integrity_mismatch")


def test_mut02_a_reused_key_and_iv(repo):
    dek, iv = secrets.token_bytes(32), secrets.token_bytes(12)
    seal(repo, payloads(repo), deks={"P01": dek, "P02": dek}, ivs={"P01": iv, "P02": iv})
    refused(repo, "dek_reused")


def test_mut03_a_reused_iv(repo):
    iv = secrets.token_bytes(12)
    seal(repo, payloads(repo), ivs={"P01": iv, "P02": iv})
    refused(repo, "iv_reused")


def test_mut04_a_parquet_in_an_included_page(repo):
    with open(repo / "site" / "releases.md", "ab") as fh:
        fh.write(payload(repo, "P01")[1])
    refused(repo, "Parquet magic")


def test_mut05_a_short_row_in_the_page(repo):
    page = repo / "site" / "index.html"
    row = rows("P01")[0]
    cells = "".join(f"<td>{row[i]:f}</td>" if isinstance(row[i], Decimal) else f"<td>{row[i]}</td>" for i in (text_at(), decimal_at(), integer_at()))
    page.write_text(page.read_text().replace("</main>", f"<table><tr>{cells}</tr></table></main>"))
    refused(repo, "clear_value", where="index.html")


def test_mut06_a_number_alone_in_brazilian_form(repo):
    page = repo / "site" / "index.html"
    brazilian = c.spellings(str(rows("P01")[0][integer_at()]))[1]
    assert "." in brazilian  # an integer of four digits or more, grouped
    page.write_text(page.read_text().replace("</main>", f"<p>Total: {brazilian}</p></main>"))
    refused(repo, "clear_value", where="index.html")


def test_mut07_the_totals_in_the_page(repo):
    page = repo / "site" / "index.html"
    totals = payload(repo, "P13")[0].decode()
    page.write_text(page.read_text().replace("</main>", f"<pre>{totals}</pre></main>"))
    refused(repo, "clear_totals", where="index.html")


def _only_the_count_says_140(repo) -> None:
    """A report of 140 rows whose only needle `140` is its row count: its
    integer grain columns are 0, so their sums (N107) are `0`, which is not
    searched; no other cell or sum is 140 (XIMPL-1-06)."""
    grain_ints = [i for i, col in enumerate(_report().columns) if col.name in _report().grain and col.type in ("INTEGER", "BIGINT")]
    many = [tuple(0 if j in grain_ints else v for j, v in enumerate(row)) for row in sf.invent(_report(), 140)]
    seal(repo, payloads(repo, P01=payload(repo, "P01", many)))
    k = contract(repo)
    totals, parquet = payload(repo, "P01", many)
    values = c.check_payload(k, k.reports["P01"], totals, parquet)
    inserted = b"<p>140</p>"
    found = [n for _code, n in c.needles([values], set()) if n in inserted]
    assert found == [b"140"], found  # the count, and nothing else, matches what the page will hold


def test_mut07b_the_row_count_alone(repo):
    """PGATE-2-02: a report of 140 rows, its count printed on the page."""
    _only_the_count_says_140(repo)
    verify(repo)  # the control: the same package, no leak
    page = repo / "site" / "index.html"
    page.write_text(page.read_text().replace("</main>", "<p>140</p></main>"))
    refused(repo, "clear_value", where="index.html")


def test_mut07b_is_caught_by_the_row_count_alone(repo, monkeypatch):
    """The counter-test: with only the row count left out of the search, the
    same page passes — so MUT-07b proves the count's inspection."""
    _only_the_count_says_140(repo)
    original = c.check_payload

    def without_the_count(contract_, report, totals, parquet):
        values = original(contract_, report, totals, parquet)
        rows = json.loads(totals)["rows"]
        values.numbers.discard(str(rows))
        return values

    monkeypatch.setattr(c, "check_payload", without_the_count)
    page = repo / "site" / "index.html"
    page.write_text(page.read_text().replace("</main>", "<p>140</p></main>"))
    verify(repo)


def test_mut07e_a_value_inside_an_integrity_hash_passes(repo):
    """N116: the count 140, held only inside a hash of the page, stands as no
    token, so the honest page passes — the case M62 measured on B's page."""
    _only_the_count_says_140(repo)
    page = repo / "site" / "index.html"
    page.write_text(page.read_text().replace("</main>", '<script integrity="sha384-Ab140Cd"></script></main>'))
    verify(repo)


def test_mut07e_would_be_refused_by_a_match_by_substring(repo, monkeypatch):
    """The counter-test: with revision 5's match by substring, the same page
    is refused — so MUT-07e proves N116's rule, not an absent needle. The
    report page's own code is left out of this copy of the site: under a
    match by substring it is refused first, as M62 measured, and this test is
    about the hash in index.html."""
    shutil.rmtree(repo / "site" / "report_assets")
    shutil.rmtree(repo / "site" / "relatorios")
    _only_the_count_says_140(repo)
    monkeypatch.setattr(c, "found", lambda needle, data: needle in data)
    page = repo / "site" / "index.html"
    page.write_text(page.read_text().replace("</main>", '<script integrity="sha384-Ab140Cd"></script></main>'))
    refused(repo, "clear_value", where="index.html")


def test_a_value_glued_to_letters_is_a_declared_limit(repo):
    """N116, §11: `140px` is not found — the limit the rule declares."""
    _only_the_count_says_140(repo)
    page = repo / "site" / "index.html"
    page.write_text(page.read_text().replace("</main>", '<p style="width:140px"></p></main>'))
    verify(repo)


def test_mut07c_a_value_in_a_manifest_label(repo):
    value = sf.ROWS["P13"][0][text_at("P13")]
    declared = [e.DeclaredProfile(p.id, p.label + (f" {value}" if p.id == "logistica" else ""), p.password, p.reports)
                for p in r.profiles(repo)]
    seal(repo, payloads(repo), declared=declared)
    refused(repo, "clear_value", where="manifest.json")


def test_mut07d_a_date_collision_refused_unlisted_and_accepted_listed(repo):
    at = _index("P12", lambda col: col.type == "TIMESTAMP WITH TIME ZONE")
    date = sf.ROWS["P12"][0][at].strftime("%Y-%m-%d %H:%M:%S+00")  # as the gate reads the instant, in UTC
    with open(repo / "site" / "releases.md", "a") as fh:
        fh.write(f"- {date} — uma linha que cita a data de um relatório.\n")
    refused(repo, "clear_value", where="releases.md")
    listed = {"about": "test", "values": [{"value": date, "reason": "a release date, public by design"}]}
    (repo / "release" / "public_values.json").write_text(json.dumps(listed))
    verify(repo)


def test_the_manifest_s_typed_fields_are_not_searched(repo):
    """N83: a cell equal to `iterations` does not collide with the manifest.
    The envelope's reader, served from stage 2.5, writes the same minimum as a
    token (`ITERATIONS_MIN = 600000;`), which the inspection rightly finds; the
    test is about the manifest, so its copy of the site leaves the reader out."""
    (repo / "site" / "report_assets" / "envelope.mjs").unlink()
    k = contract(repo)
    data = [replaced(sf.invent(k.reports["P01"], 1)[0], text_at(), "600000")]
    seal(repo, payloads(repo, P01=(sf.totals(k, k.reports["P01"], data), sf.parquet(k.reports["P01"], data))))
    verify(repo)


# --- MUT-08 to 10: the inventory and the entitlements -----------------------------------------


def _declared(repo, change):
    return [e.DeclaredProfile(p.id, p.label, p.password, change(p)) for p in r.profiles(repo)]


def test_mut08_a_missing_view(repo):
    declared = _declared(repo, lambda p: tuple(x for x in p.reports if x != "P02"))
    out = payloads(repo)
    del out["P02"]
    seal(repo, out, declared=declared)
    refused(repo, "inventory_exact")


def test_mut09_an_extra_view(repo):
    declared = _declared(repo, lambda p: (*p.reports, "P17") if p.id == "diretoria" else p.reports)
    seal(repo, payloads(repo, P17=payload(repo, "P01")), declared=declared)
    refused(repo, "inventory_exact")


def test_mut10_an_entitlement_changed(repo):
    declared = _declared(repo, lambda p: ("P01", "P13") if p.id == "logistica" else p.reports)
    seal(repo, payloads(repo), declared=declared)
    refused(repo, "entitlements_exact")


def test_declarations_agree_on_the_two_trusted_files(repo):
    path = repo / "release" / "contract.json"
    data = json.loads(path.read_text())
    data["reports"]["P17"] = data["reports"]["P01"]
    path.write_text(json.dumps(data))
    refused(repo, "declarations_agree")


# --- MUT-11 to 19: the Parquet against the contract ----------------------------------------------


def test_mut11_a_changed_type(repo):
    seal(repo, payloads(repo, P01=payload(repo, "P01", types={name_at("P01", decimal_at()): "DOUBLE"})))
    refused(repo, "schema_exact", where="P01")


@pytest.mark.parametrize("change", ["renamed", "dropped", "reordered"])
def test_mut12_a_column_renamed_dropped_or_reordered(repo, change):
    import duckdb

    k = contract(repo)
    base = sf.parquet(k.reports["P01"], rows("P01"))
    tmp = repo / "t.parquet"
    tmp.write_bytes(base)
    names = [f'"{col.name}"' for col in k.reports["P01"].columns]
    select = {"renamed": ", ".join([names[0] + " AS outro_nome", *names[1:]]), "dropped": ", ".join(names[:-1]),
              "reordered": ", ".join([names[1], names[0], *names[2:]])}[change]
    out = repo / "m.parquet"
    duckdb.connect().execute(f"COPY (SELECT {select} FROM read_parquet('{tmp}')) TO '{out}' (FORMAT parquet)")
    seal(repo, payloads(repo, P01=payload(repo, "P01", parquet=out.read_bytes())))
    refused(repo, "schema_exact", where="P01")


def test_mut13_a_duplicated_row(repo):
    data = rows("P01") + [rows("P01")[0]]
    seal(repo, payloads(repo, P01=payload(repo, "P01", data)))
    refused(repo, "grain_unique", where="P01")


def test_mut14_a_null_where_the_contract_forbids_it(repo):
    data = rows("P01")
    data[1] = replaced(data[1], decimal_at(), None)
    seal(repo, payloads(repo, P01=payload(repo, "P01", data)))
    refused(repo, "not_null", where=name_at("P01", decimal_at()))


def _a_cent_more(repo) -> dict:
    """The first decimal sum, one unit more at its scale."""
    name = name_at("P01", decimal_at())
    value = Decimal(json.loads(payload(repo, "P01")[0])["sums"][name])
    return {name: f"{value + Decimal(1).scaleb(-_report().column(name).scale):f}"}


def _totals(repo, report="P01", **change) -> bytes:
    body = json.loads(payload(repo, report)[0])
    for key, value in change.items():
        if key == "sum":
            body["sums"].update(value)
        else:
            body[key] = value
    return json.dumps(body).encode()


@pytest.mark.parametrize(
    "totals, code",
    [
        (lambda repo: _totals(repo, rows=5), "totals_rows"),
        (lambda repo: _totals(repo, sum=_a_cent_more(repo)), "totals_sums"),
    ],
    ids=["rows_off_by_one", "sum_off_by_a_cent"],
)
def test_mut15_totals_that_do_not_match(repo, totals, code):
    seal(repo, payloads(repo, P01=payload(repo, "P01", totals=totals(repo))))
    refused(repo, code, where="P01")


@pytest.mark.parametrize(
    "totals",
    [
        lambda repo: _totals(repo).replace(b'{"contract_version": 1', b'{"contract_version": 1, "contract_version": 1', 1),
        lambda repo: _totals(repo, sum={name_at("P01", decimal_at()): 14.0}),
        lambda repo: _totals(repo, extra=1),
    ],
    ids=["duplicate_key", "sum_as_a_number", "extra_key"],
)
def test_mut16_totals_malformed(repo, totals):
    seal(repo, payloads(repo, P01=payload(repo, "P01", totals=totals(repo))))
    refused(repo, "totals_shape", where="P01")


@pytest.mark.parametrize("key", ["contract_version", "report_version"])
def test_mut17_totals_of_another_version(repo, key):
    seal(repo, payloads(repo, P01=payload(repo, "P01", totals=_totals(repo, **{key: 2}))))
    refused(repo, "totals_version", where="P01")


def _invalid_utf8_parquet(repo) -> bytes:
    k = contract(repo)
    raw = sf.parquet(k.reports["P01"], rows("P01"), options="COMPRESSION uncompressed, DICTIONARY_SIZE_LIMIT 0")
    value = rows("P01")[1][text_at()].encode()
    assert value in raw
    return raw.replace(value, value[:-1] + b"\xff", 1)


@pytest.mark.parametrize("parquet", [lambda repo: b"PAR1" + b"\x00" * 64 + b"PAR1", _invalid_utf8_parquet], ids=["garbage", "invalid_utf8"])
def test_mut18_a_parquet_duckdb_cannot_read(repo, parquet):
    seal(repo, payloads(repo, P01=payload(repo, "P01", parquet=parquet(repo))))
    message = refused(repo, "parquet_unreadable")
    assert "fixture" not in message


def test_mut19_a_parquet_over_the_content_bound(repo):
    wide = [replaced(row, text_at(), f"fixture_{i:02d}_" + "x" * (1024 * 1024)) for i, row in enumerate(sf.invent(_report(), 65))]
    seal(repo, payloads(repo, P01=payload(repo, "P01", wide)))
    refused(repo, "content_bound", where="P01")


# --- MUT-20, 21: against the package live ----------------------------------------------------------


def _live_material(repo, live):
    manifest = e.validate_manifest(live[0])
    deks = dict(zip(sorted(manifest.reports), r._deks(manifest, live[1], {p.id: p.password for p in r.profiles(repo)})))
    ivs = {rid: e.parse_header(live[1][manifest.reports[rid].file])[0].iv for rid in manifest.reports}
    salts = {pid: p.salt for pid, p in manifest.profiles.items()}
    return manifest, deks, ivs, salts


def test_mut20_the_live_package_id_with_one_envelope_resealed(repo):
    live = committed(repo)
    manifest, deks, ivs, salts = _live_material(repo, live)
    seal(repo, payloads(repo), package_id=manifest.package_id, salts=salts,
         deks={k: v for k, v in deks.items() if k != "P02"}, ivs={k: v for k, v in ivs.items() if k != "P02"})
    refused(repo, "package_id_reused", live=lambda: live)


@pytest.mark.parametrize("field, code", [("deks", "dek_reused"), ("ivs", "iv_reused"), ("salts", "salt_reused")])
def test_mut21_a_new_package_reusing_live_material(repo, field, code):
    live = committed(repo)
    _, deks, ivs, salts = _live_material(repo, live)
    choose = {"deks": {"deks": {"P13": deks["P13"]}}, "ivs": {"ivs": {"P13": ivs["P13"]}},
              "salts": {"salts": {"diretoria": secrets.token_bytes(16), "logistica": salts["logistica"]}}}[field]
    seal(repo, payloads(repo), **choose)
    refused(repo, code, live=lambda: live)


def test_read_live_refuses_anything_but_200_or_404():
    assert r.read_live("s", get=lambda url: (404, b"")) is r.NO_LIVE
    with pytest.raises(r.Refused, match="live_unreadable"):
        r.read_live("s", get=lambda url: (503, b""))


def test_read_live_refuses_an_envelope_unlike_its_manifest(repo):
    manifest, files = committed(repo)
    served = {f"https://s.web.app/package/{name}": data[:-1] + b"\x00" for name, data in files.items()}
    served["https://s.web.app/package/manifest.json"] = manifest
    with pytest.raises(r.Refused, match="does not match"):
        r.read_live("s", get=lambda url: (200, served[url]))


# --- MUT-22 to 25: preview binds the live version, promote checks it ----------------------------


class Hosting:
    """Hosting's API, as `channel` and `version_files` read it."""

    def __init__(self, version=None, released="2026-11-06T10:00:00Z", files=()):
        self.version, self.released, self.files, self.fail = version, released, list(files), False

    def channel(self, site, name, token):
        if self.fail:
            raise r.Refused("channel live of s: 503")
        if self.version is None:
            return {"name": "live"}
        return {"release": {"version": {"name": f"sites/s/versions/{self.version}"}, "releaseTime": self.released}}

    def version_files(self, site, version, token):
        assert version == self.version
        return {p: "h" for p in self.files}


@pytest.fixture
def hosting(monkeypatch):
    h = Hosting()
    monkeypatch.setattr(r, "channel", h.channel)
    monkeypatch.setattr(r, "version_files", h.version_files)
    return h


PATHS = ["package/P01.a.bice", "package/P02.b.bice"]


def record(live, at="2026-11-06T10:30:00Z"):
    return {"live": live, "checked_at": at}


def test_bind_live_first_release_with_no_live_release(hosting):
    assert r.bind_live("s", record("none"), "t") == "none"


def test_bind_live_first_release_with_a_version_holding_no_package(hosting):
    hosting.version, hosting.files = "vEmpty", ["index.html"]
    assert r.bind_live("s", record("none"), "t") == "vEmpty"


def test_bind_live_binds_the_compared_version(hosting):
    hosting.version, hosting.files = "vA", [*PATHS, "package/manifest.json", "index.html"]
    assert r.bind_live("s", record(PATHS), "t") == "vA"


def test_mut23_a_package_appeared_after_verify(hosting):
    hosting.version, hosting.files = "vA", [*PATHS, "package/manifest.json"]
    with pytest.raises(r.Refused, match="live changed during this run"):
        r.bind_live("s", record("none"), "t")


def test_mut25_a_release_within_the_margin(hosting):
    hosting.version, hosting.files, hosting.released = "vA", [*PATHS, "package/manifest.json"], "2026-11-06T10:25:00Z"
    with pytest.raises(r.Refused, match="live changed during this run"):
        r.bind_live("s", record(PATHS), "t")


def test_bind_live_refuses_other_paths(hosting):
    hosting.version, hosting.files = "vB", ["package/P01.c.bice", "package/manifest.json"]
    with pytest.raises(r.Refused, match="live changed during this run"):
        r.bind_live("s", record(PATHS), "t")


def test_bind_live_an_api_failure_is_its_own_refusal(hosting):
    hosting.fail = True
    with pytest.raises(r.Refused, match="live could not be read"):
        r.bind_live("s", record(PATHS), "t")


def _promote(hosting, version, live_version, cloned):
    def run(cmd, check):
        cloned.append(cmd)
        hosting.version = version
        import subprocess
        return subprocess.CompletedProcess(cmd, 0)
    return r.promote("s", version, live_version, "t", run=run)


def test_promote_when_live_is_still_the_bound_version(hosting):
    hosting.version, cloned = "vA", []
    assert _promote(hosting, "vB", "vA", cloned) == "promoted" and cloned


def test_promote_first_release_against_none(hosting):
    cloned = []
    assert _promote(hosting, "vB", "none", cloned) == "promoted" and cloned


def test_promote_rerun_of_a_success_is_already_live(hosting):
    hosting.version, cloned = "vB", []
    assert _promote(hosting, "vB", "vA", cloned) == "already live" and not cloned


@pytest.mark.parametrize("now_live", ["vA2", None], ids=["mut22_mut24_another_version", "live_emptied"])
def test_mut22_mut24_live_changed_since_the_preview(hosting, now_live):
    """PGATE-1-01 and PGATE-4-01: whatever reached live since, even A's own
    envelopes under another manifest, is another version ID."""
    hosting.version, cloned = now_live, []
    with pytest.raises(r.Refused, match="live changed since this preview"):
        _promote(hosting, "vR", "vA", cloned)
    assert not cloned


def test_promote_an_api_failure_before_the_clone(hosting):
    hosting.fail, cloned = True, []
    with pytest.raises(r.Refused, match="live could not be read"):
        _promote(hosting, "vB", "vA", cloned)
    assert not cloned


def test_a_record_without_live_version_is_refused():
    raw = json.dumps({"pr": 7, "head_sha": "h", "candidate_run": 1, "version": "v", "channel": "pr-7", "url": "u",
                      "expires": "2026-12-01T00:00:00Z", "digest": "d"}).encode()
    run = {"id": 1, "path": ".github/workflows/publish.yml", "event": "workflow_run", "head_branch": "main",
           "conclusion": "success", "run_started_at": "2026-11-06T01:00:00Z", "run_attempt": 1}
    with pytest.raises(r.Refused, match="no live version"):
        r.select_record([run], "h", lambda _: [{"id": 5, "name": "release-record"}], lambda _: raw)


def test_check_listing_refuses_a_changed_artifact(repo):
    deploy = repo / "deploy"
    r.build(repo, deploy)
    body = r.verify(repo, deploy, live=no_live)
    r.check_listing(deploy, body)
    (deploy / "index.html").write_text("changed")
    with pytest.raises(r.Refused, match="changed"):
        r.check_listing(deploy, body)


# --- §7: what a refusal prints -----------------------------------------------------------------------


def markers(repo, before: set[str]) -> set[str]:
    """GIMPL-2-01: what the candidate itself holds, read after the mutation —
    each report decrypted, its totals, its cells (texts, dates, decimals in
    both spellings, integers of three or more digits) and its current DEKs in
    hex. A report DuckDB cannot read contributes the honest fixture's values
    (`before`), from which its mutation was made. The refusal texts of these
    cases carry no hexadecimal name, so an integer cannot match by chance."""
    import duckdb

    manifest_raw, files = committed(repo)
    m = e.validate_manifest(manifest_raw)
    passwords = {p.id: p.password for p in r.profiles(repo)}
    out = {"fixture_"} | before
    for rid, entry in m.reports.items():
        pid = sorted(m.entitled(rid))[0]
        totals, parquet = e.open_report(m, files[entry.file], rid, e.login(m, pid, passwords[pid]))
        out.add(totals.decode("utf-8", "replace"))
        try:  # each scalar of the totals too, as the candidate holds it (GIMPL-3-01)
            body = json.loads(totals)
            scalars = [str(body.get("rows", ""))] + [str(v) for v in (body.get("sums") or {}).values()]
        except (ValueError, AttributeError):
            scalars = []
        for text in scalars:
            if c._CANONICAL.fullmatch(text) and (c.eligible_number(text) or len(text.lstrip("-")) >= 3):
                out.update(c.spellings(text))
        path = repo / f"{rid}.markers.parquet"
        path.write_bytes(parquet)
        try:
            cells = duckdb.connect().execute(f"SELECT * FROM read_parquet('{path}')").fetchall()
        except Exception:
            continue
        for row in cells:
            for value in row:
                if value is None or isinstance(value, bool):
                    continue
                text = f"{value:f}" if isinstance(value, Decimal) else str(value)
                if isinstance(value, (int, Decimal)):
                    if c.eligible_number(text) or (isinstance(value, int) and len(text.lstrip("-")) >= 3):
                        out.update(c.spellings(text))
                else:
                    out.add(text)
    for dek in r._deks(m, files, passwords):
        out.update({dek.hex(), dek.hex().upper()})
    return out


def honest_markers(repo) -> set[str]:
    k = contract(repo)
    out = set()
    for rid, data in sf.ROWS.items():
        out.add(sf.totals(k, k.reports[rid], data).decode())
        for row in data:
            for value in row:
                if isinstance(value, str):
                    out.add(value)
                elif isinstance(value, Decimal) and value != value.to_integral_value():
                    out.update(c.spellings(f"{value:f}"))
    return out


def _cli_mutations():
    return {
        "mut11_type": lambda repo: seal(repo, payloads(repo, P01=payload(repo, "P01", types={name_at("P01", decimal_at()): "DOUBLE"}))),
        "mut13_grain": lambda repo: seal(repo, payloads(repo, P01=payload(repo, "P01", rows("P01") + [rows("P01")[0]]))),
        "mut15_sum": lambda repo: seal(repo, payloads(repo, P01=payload(repo, "P01", totals=_totals(repo, sum=_a_cent_more(repo))))),
        "mut16_shape": lambda repo: seal(repo, payloads(repo, P01=payload(repo, "P01", totals=_totals(repo, extra=1)))),
        "mut17_version": lambda repo: seal(repo, payloads(repo, P13=payload(repo, "P13", totals=_totals(repo, "P13", report_version=2)))),
        "mut18_utf8": lambda repo: seal(repo, payloads(repo, P01=payload(repo, "P01", parquet=_invalid_utf8_parquet(repo)))),
        "mut05_page": lambda repo: (repo / "site" / "index.html").write_text(f"<p>{rows('P01')[0][text_at()]} {rows('P01')[0][decimal_at()]:f}</p>"),
        "mut07_totals": lambda repo: (repo / "site" / "index.html").write_text(payload(repo, "P13")[0].decode()),
    }


@pytest.mark.parametrize("case", sorted(_cli_mutations()))
def test_the_cli_prints_no_value_of_a_refused_package(repo, monkeypatch, capfd, tmp_path, case):
    """PGATE-1-02, GIMPL-1-04: through the CLI, every negative case — stdout,
    stderr, native ones included, and the step summary — holds no decrypted
    value and no key, and no release record is written."""
    before = honest_markers(repo)
    _cli_mutations()[case](repo)
    honest = markers(repo, before)
    deploy = repo / "deploy"
    r.build(repo, deploy)
    summary, record = tmp_path / "summary.md", tmp_path / "rel.json"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(r, "ROOT", repo)
    monkeypatch.setattr(r, "read_live", lambda site: r.NO_LIVE)
    with pytest.raises(r.Refused) as expected:  # the one refusal the gate gives this case
        r.verify(repo, deploy, live=no_live)
    capfd.readouterr()
    assert r.main(["verify", "--deploy", str(deploy), "--record", str(record), "--site", "s"]) == 1
    out, err = capfd.readouterr()
    # An allowlist, not only markers (GIMPL-4-01): stdout and the summary hold exactly the refusal
    # line, stderr nothing — so no value of any length, a short count included, can be printed.
    line = f"refused: {expected.value}\n"
    assert (out, err, summary.read_text()) == (line, "", line)
    assert not record.exists()
    leaked = sorted(m for m in honest if m in out + err + summary.read_text())
    assert not leaked, leaked


# --- the edges of each check ----------------------------------------------------------------------


def _check(columns, sums, data, grain=None):
    report = c.Report("P01", 1, tuple(c.Column(n, t, nl) for n, t, nl in columns), tuple(grain or [columns[0][0]]), tuple(sums))
    k = c.Contract(1, {"P01": report})
    return c.check_payload(k, report, sf.totals(k, report, data), sf.parquet(report, data))


ID = ("id", "INTEGER", False)


@pytest.mark.parametrize(
    "column, values",
    [
        (("v", "DECIMAL(18,2)", False), [Decimal("9999999999999999.99"), Decimal("9999999999999999.99"), Decimal("-9999999999999999.99")]),
        (("v", "DECIMAL(18,2)", False), [Decimal("-9999999999999999.99"), Decimal("9999999999999999.99"), Decimal("9999999999999999.99")]),
        (("v", "BIGINT", False), [9223372036854775807, 9223372036854775807, -9223372036854775808]),
        (("v", "DECIMAL(18,0)", False), [5, -3]),
        (("v", "DECIMAL(18,2)", False), [Decimal("0.75"), Decimal("-0.75")]),
        (("v", "DECIMAL(18,2)", True), [None, None]),
        (("v", "SMALLINT", False), []),
    ],
    ids=["decimal_limit", "decimal_limit_other_order", "bigint_limits", "scale_zero", "negative_zero", "all_null", "no_row"],
)
def test_sums_exact_at_the_edges(column, values):
    data = [(i, v) for i, v in enumerate(values)]
    got = _check([ID, column], ["v"], data)
    assert got.report == "P01"


def test_a_sum_of_more_than_18_digits_is_refused_by_the_contract():
    raw = json.dumps({"contract_version": 1, "reports": {"P01": {"version": 1, "columns": [
        {"name": "id", "type": "INTEGER", "nullable": False}, {"name": "v", "type": "DECIMAL(19,2)", "nullable": False}],
        "grain": ["id"], "sums": ["v"]}}}).encode()
    with pytest.raises(c.Refused, match="contract_invalid"):
        c.load_contract(raw)


def test_the_content_bound_counts_utf8_bytes_and_zero_for_nothing():
    for data in ([(1, "ação"), (2, "fixture_a")], [], [(1, None)]):
        _check([ID, ("t", "VARCHAR", True)], [], data)


@pytest.mark.parametrize(
    "canonical, expected",
    [("-1234.50", ["-1234.50", "-1.234,50", "-1234,50"]), ("1140", ["1140", "1.140"]), ("1234567", ["1234567", "1.234.567"]), ("12.5", ["12.5", "12,5"])],
)
def test_the_three_numeric_spellings(canonical, expected):
    assert c.spellings(canonical) == expected


@pytest.mark.parametrize("value, eligible", [("12", False), ("100", True), ("12.00", False), ("0.05", True), ("-7", False), ("1140", True)])
def test_which_numbers_are_searched(value, eligible):
    assert c.eligible_number(value) is eligible


@pytest.mark.parametrize("needle, data, expected", [
    (b"140", b"<td>140</td>", True),  # a cell, as MUT-05 plants it
    (b"140", b"Total: 140.", True),  # a full stop with no digit after is no separator
    (b"140", b"(140)", True),
    (b"140", b"140", True),
    (b"140", b"x140 140", True),  # the second occurrence stands
    (b"140", b"sha384-Ab140Cd", False),  # inside an integrity hash
    (b"140", b"1140", False),
    (b"140", b"1405", False),
    (b"140", b"140140", False),
    (b"140", b"140.5", False),  # the head of a longer number
    (b"140", b"1.140", False),  # its tail
    (b"140", b"140,50", False),
    (b"140", b"140px", False),  # glued to letters: the declared limit
    (b"-140", b"x-140", True),  # the sign is no glue, so that edge has no neighbour rule
    (b"1.234,50", b"R$ 1.234,50", True),
    (b"store", b'cache: "no-store"', True),  # a hyphen does not join: M62's case
    (b"Casa", b"Casas", False),
    (b"Casa", b"Casa e Cozinha", True),
    ("Logística".encode(), "Logísticas".encode(), False),
    ("ística".encode(), "Logística".encode(), False),  # a non-ASCII edge is glue
    (b"Log", "Logística".encode(), False),
])
def test_a_value_counts_only_as_a_token(needle, data, expected):
    """N116: the inspection's one match (§6), used by `verify` and by the
    exporter's `collisions`."""
    assert c.found(needle, data) is expected


@pytest.mark.parametrize("text, scale, ok", [("0.00", 2, True), ("-0.00", 2, False), ("01.00", 2, False), ("1.5", 2, False), ("7", 0, True), ("7.0", 0, False), ("-12.34", 2, True)])
def test_the_canonical_decimal_form(text, scale, ok):
    assert c.canonical_ok(text, scale) is ok


# --- GIMPL-1: the order of the checks, the live boundaries, the version types ------------------


def test_declarations_agree_before_any_candidate_byte(repo, monkeypatch):
    """GIMPL-1-01: disagreeing declarations stop the gate before the candidate is listed."""
    path = repo / "release" / "contract.json"
    data = json.loads(path.read_text())
    data["reports"]["P17"] = data["reports"]["P01"]
    path.write_text(json.dumps(data))
    deploy = repo / "deploy"
    r.build(repo, deploy)
    (deploy / "forbidden.txt").write_text("x")
    monkeypatch.setattr(r, "listing", lambda d: pytest.fail("the candidate was read"))
    with pytest.raises(r.Refused, match="declarations_agree"):
        r.verify(repo, deploy, live=no_live)


@pytest.mark.parametrize(
    "case, code",
    [
        (lambda repo: payload(repo, "P01", types={name_at("P01", decimal_at()): "DOUBLE"}, totals=_totals(repo, contract_version=2)), "schema_exact"),
        (lambda repo: payload(repo, "P01", types={name_at("P01", decimal_at()): "DOUBLE"}, totals=_totals(repo, extra=1)), "schema_exact"),
        (lambda repo: payload(repo, "P01", [rows("P01")[0], replaced(rows("P01")[1], decimal_at(), None)], totals=_totals(repo, extra=1)), "not_null"),
        (lambda repo: payload(repo, "P01", rows("P01") + [rows("P01")[0]], totals=_totals(repo, contract_version=2)), "grain_unique"),
    ],
    ids=["schema_then_version", "schema_then_shape", "null_then_shape", "grain_then_version"],
)
def test_the_parquet_checks_come_before_the_totals(repo, case, code):
    """GIMPL-1-02: §4's order — schema, nulls, grain, then the totals."""
    seal(repo, payloads(repo, P01=case(repo)))
    refused(repo, code, where="P01")


@pytest.mark.parametrize("key", ["contract_version", "report_version"])
def test_a_boolean_version_is_refused(repo, key):
    """GIMPL-1-05: JSON's `true` is not the version 1."""
    seal(repo, payloads(repo, P01=payload(repo, "P01", totals=_totals(repo, **{key: True}))))
    refused(repo, "totals_version", where="P01")


def test_read_live_a_transport_failure_is_live_unreadable():
    with pytest.raises(r.Refused, match="live_unreadable"):
        r.read_live("s", get=lambda url: (0, b""))


def test_public_get_turns_a_transport_failure_into_no_status(monkeypatch):
    import urllib.error

    class Opener:
        def open(self, *a, **k):
            raise urllib.error.URLError("temporary DNS failure")

    monkeypatch.setattr(r.urllib.request, "build_opener", lambda *a: Opener())
    assert r._public_get("https://s.web.app/package/manifest.json") == (0, b"")


def _raise_transport(*a, **k):
    import urllib.error
    raise urllib.error.URLError("temporary DNS failure")


def test_bind_live_a_transport_failure(monkeypatch):
    monkeypatch.setattr(r, "channel", _raise_transport)
    with pytest.raises(r.Refused, match="live could not be read"):
        r.bind_live("s", record(PATHS), "t")


def test_bind_live_a_release_time_without_offset(hosting):
    hosting.version, hosting.files, hosting.released = "vA", [*PATHS, "package/manifest.json"], "2026-11-06T10:00:00"
    with pytest.raises(r.Refused, match="live could not be read"):
        r.bind_live("s", record(PATHS), "t")


def test_promote_a_transport_failure_clones_nothing(monkeypatch):
    monkeypatch.setattr(r, "channel", _raise_transport)
    with pytest.raises(r.Refused, match="nothing was cloned"):
        r.promote("s", "vB", "vA", "t", run=lambda cmd, check: pytest.fail("cloned"))


def test_promote_a_failed_read_back_is_unconfirmed(monkeypatch):
    import subprocess
    reads = iter([{"release": {"version": {"name": "sites/s/versions/vA"}}}])

    def channel(*a):
        try:
            return next(reads)
        except StopIteration:
            _raise_transport()

    monkeypatch.setattr(r, "channel", channel)
    with pytest.raises(r.Refused, match="unconfirmed"):
        r.promote("s", "vB", "vA", "t", run=lambda cmd, check: subprocess.CompletedProcess(cmd, 0))


@pytest.mark.parametrize("command", ["bind-live", "promote"])
def test_the_cli_turns_a_transport_failure_into_a_refusal(monkeypatch, capfd, tmp_path, command):
    monkeypatch.setattr(r, "channel", _raise_transport)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    rec = tmp_path / "rel.json"
    rec.write_text(json.dumps(record(PATHS)))
    argv = {"bind-live": ["bind-live", "--site", "s", "--record", str(rec)],
            "promote": ["promote", "--site", "s", "--version", "vB", "--live-version", "vA"]}[command]
    assert r.main(argv) == 1
    out, err = capfd.readouterr()
    assert "Traceback" not in out + err
    assert "live could not be read" in summary.read_text()


class _Body:
    """A response whose body cannot be read whole, or is not gzip."""

    def __init__(self, failure, encoding="identity"):
        self.failure, self.status, self.headers = failure, 200, {"Content-Encoding": encoding}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        if self.failure == "truncated":
            import http.client
            raise http.client.IncompleteRead(b"par", 100)
        return b"not gzip at all"


@pytest.mark.parametrize("failure, encoding", [("truncated", "identity"), ("gzip", "gzip")])
def test_the_cli_a_broken_live_body_is_live_unreadable(repo, monkeypatch, capfd, tmp_path, failure, encoding):
    """GIMPL-2-02: through the real public GET, a truncated body and a broken
    gzip stream are refusals, with their summary, no traceback and no record."""

    class Opener:
        def open(self, *a, **k):
            return _Body(failure, encoding)

    monkeypatch.setattr(r.urllib.request, "build_opener", lambda *a: Opener())
    deploy = repo / "deploy"
    r.build(repo, deploy)
    summary, rec = tmp_path / "summary.md", tmp_path / "rel.json"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(r, "ROOT", repo)
    assert r.main(["verify", "--deploy", str(deploy), "--record", str(rec), "--site", "s"]) == 1
    out, err = capfd.readouterr()
    assert "Traceback" not in out + err and not rec.exists()
    assert "live_unreadable" in summary.read_text()
