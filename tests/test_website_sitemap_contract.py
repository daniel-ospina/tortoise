"""The public crawler surface: one index, on its own host, with nothing dead in it.

⚠️ THIS FILE IS THE SURVIVOR OF `#14948` (wave 2), not a new suite. It replaces
`tests/test_website_docs_consistency.py` (9,426 lines, 117 tests, 29.81 s measured
locally), which pinned public-copy PROSE — the Point status vocabulary on
`docs.html`, the FAQ's `confidence` sentence, the ontology citation, word-set
equality between the two pages, an attribute allowlist, and ~5,000 lines of HTML
slicing/parsing torture over `tests/_html_links.py`. Under `#14948`'s ruling a
test that reads a document's wording is measuring the artifact: it reds on any
copy edit, and its only repair is re-wording the pin.

Two of its subjects are NOT prose and are kept here, because each names a
customer-visible failure the marketing pages are the product:

* `/sitemap.xml` must be a sitemap INDEX whose every `<loc>` sits on the ONE
  marketing host the middleware actually serves. #11615 was `premiselabs.co/sitemap.xml`
  answering **404** — the first path every crawler, SEO tool and Search Console box
  probes. #11623 was the inverse: an index naming children on `tortoise.` and
  `app.premiselabs.co`, which the Sitemaps protocol forbids for an index file, so a
  crawler discards it whole.
* Every sitemap this tree SERVES must be reachable from `robots.txt`, and every URL
  `robots.txt` advertises must have a file (or a Pages Function) behind it. Each
  half alone is vacuous — the reachability closure is tautological if it is seeded
  from the index's own children, and an advertised 404 is worse than an
  unadvertised sitemap.

The population is DERIVED from the tree (files found by ROOT ELEMENT, not by
filename) rather than hand-listed, so a new sitemap is held to it the moment it
lands. The one host constant is READ from `functions/_middleware.ts` instead of
restated, because copy that drifts from the host the pages are served on IS the
#11623 defect.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlparse
from xml.etree import ElementTree

REPO_ROOT = Path(__file__).resolve().parent.parent
WEBSITE = REPO_ROOT / "website"
SITEMAP_INDEX = WEBSITE / "sitemap.xml"
ROBOTS_TXT = WEBSITE / "robots.txt"
SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
SITEMAP_ROOT_ELEMENTS = frozenset({"urlset", "sitemapindex"})

#: The hosts this Pages project serves, used to reject a `<loc>` on a foreign site.
SITE_HOSTS = frozenset({
    "premiselabs.co",
    "tortoise.premiselabs.co",
    "app.premiselabs.co",
})


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _xml_locs(path: Path) -> list[str]:
    """Every `<loc>` in a sitemap or sitemap index, PARSED rather than regexed."""
    root = ElementTree.parse(path).getroot()
    return [(el.text or "").strip() for el in root.iter(f"{SITEMAP_NS}loc")]


def _sitemap_root_tag(path: Path) -> str:
    return ElementTree.parse(path).getroot().tag


def _is_sitemap_document(path: Path) -> bool:
    """True when `path` is a sitemap by CONTENT, whatever it is called.

    ⛔ An unreadable file is not an absent sitemap: a name that claims to be one but
    does not parse is a REFUSAL, not a silent drop — otherwise a truncated
    `sitemap-extra.xml` that robots.txt and the index both advertise is served to
    crawlers as unreadable XML with this module green.
    """
    try:
        root_element = _sitemap_root_tag(path).rsplit("}", 1)[-1]
    except ElementTree.ParseError as exc:
        if "sitemap" in path.name.lower():
            raise AssertionError(
                f"{path} is named as a sitemap but does not parse as XML ({exc}). A "
                "crawler discards an unparseable sitemap WHOLE, so every URL it carries "
                "is invisible even though robots.txt and the index advertise it. Repair "
                "the file rather than letting the walk drop it"
            ) from exc
        return False
    if root_element not in SITEMAP_ROOT_ELEMENTS and "sitemap" in path.name.lower():
        raise AssertionError(
            f"{path} claims to be a sitemap by NAME but its root element is "
            f"<{root_element}>, not one of {sorted(SITEMAP_ROOT_ELEMENTS)}. Rename it, or "
            "give it the sitemap root it claims"
        )
    return root_element in SITEMAP_ROOT_ELEMENTS


def _published_sitemaps(root: Path) -> list[Path]:
    """Every sitemap document directly under `root`, the entry-point index excluded."""
    return [
        path
        for path in sorted(root.glob("*.xml"))
        if path.name != "sitemap.xml" and _is_sitemap_document(path)
    ]


def _robots_sitemap_urls(path: Path = ROBOTS_TXT) -> list[str]:
    """The `Sitemap:` lines a robots.txt advertises, in file order."""
    urls = []
    for line in _read(path).splitlines():
        line = line.split("#", 1)[0].strip()
        if line.lower().startswith("sitemap:"):
            urls.append(line.split(":", 1)[1].strip())
    return urls


def _function_serves(path: str) -> bool:
    """True when a Cloudflare Pages Function serves this route.

    A route is Function-served when the Functions tree holds a handler at or above
    it: `functions/<path>.ts|js`, `functions/<path>/index.ts|js`, or an ancestor
    catch-all `functions/<dir>/[[path]].ts|js` (Pages matches `[[path]]` against
    zero or more segments, so it owns the bare parent route too). `_`-prefixed
    segments are reserved by Cloudflare and never served.
    """
    parts = [p for p in path.strip("/").split("/") if p]
    if not parts or ".." in parts:
        return False
    if any(p.startswith("_") for p in parts):
        return False
    functions = WEBSITE / "functions"
    targets = []
    targets.append(functions.joinpath(*parts))
    for depth in range(len(parts), 0, -1):
        targets.append(functions.joinpath(*parts[:depth], "index"))
        targets.append(functions.joinpath(*parts[:depth], "[[path]]"))
    return any(
        t.with_name(t.name + ext).is_file() for t in targets for ext in (".ts", ".js")
    )


def _sitemap_file_for(url: str) -> Path | None:
    """The file in this tree that serves a sitemap URL, or None if nothing does.

    Three shapes exist: a static XML file under `website/`, a Pages Function under
    `website/functions/` (the blog's sitemap is generated from published posts), and
    the dashboard's own copy in its separate project.
    """
    parsed = urlparse(url)
    path = parsed.path.lstrip("/")
    if parsed.netloc == "app.premiselabs.co":
        candidate = WEBSITE / "apps" / "dashboard" / "public" / path
        return candidate if candidate.is_file() else None
    if path.endswith(".xml"):
        candidate = WEBSITE / path
        if candidate.is_file():
            return candidate
        handler = WEBSITE / "functions" / f"{path}.ts"
        if handler.is_file():
            return handler
        if _function_serves(f"/{path}"):
            return WEBSITE / "functions" / path.split("/")[0] / "[[path]].ts"
    return None


def _function_sitemap_paths() -> set[str]:
    """URL paths served by a Pages Function whose filename IS `sitemap.xml.ts`.

    DERIVED from the tree, because the walk over `website/*.xml` cannot see these:
    the blog's sitemap is generated at request time from published posts.
    """
    return {
        "/" + str(path.relative_to(WEBSITE / "functions"))[: -len(".ts")]
        for path in (WEBSITE / "functions").rglob("sitemap.xml.ts")
    }


def _advertised_sitemaps() -> set[str]:
    """Every sitemap URL a crawler reaches from robots.txt, transitively.

    robots.txt names the INDEX rather than each child (what Google documents for a
    sitemap index), so the relation cannot be textual set equality: start from the
    `Sitemap:` lines and, for every advertised document that is an INDEX, add its
    children, until nothing new appears.
    """
    reached = set(_robots_sitemap_urls())
    queue = list(reached)
    while queue:
        document = _sitemap_file_for(queue.pop())
        # A Function-served sitemap cannot be a static index here: handing a `.ts`
        # handler to an XML parser raises rather than answering.
        if document is None or document.suffix != ".xml":
            continue
        if _sitemap_root_tag(document) != f"{SITEMAP_NS}sitemapindex":
            continue
        for child in _xml_locs(document):
            if child not in reached:
                reached.add(child)
                queue.append(child)
    return reached


REDIRECTS = WEBSITE / "_redirects"


def test_the_other_conventional_entry_point_redirects_to_the_index() -> None:
    """`/sitemap_index.xml` is the OTHER convention tools probe, and it must not 404.

    `#11615` was the conventional entry point answering 404; Yoast and most site auditors
    probe `/sitemap_index.xml` instead. `website/_redirects` sends it to the canonical
    index — and the e2e layer provably cannot catch its removal, because
    `tests/e2e/test_blog.py` states redirects are FOLLOWED by design ("a 301 onto a
    sitemap document is accepted"), so a row directing the conventional path away keeps
    every remaining sitemap assertion green.
    """
    rules: dict[str, str] = {}
    for line in _read(REDIRECTS).splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2:
            rules[parts[0]] = parts[1]
    assert rules.get("/sitemap_index.xml") == "/sitemap.xml", (
        "`/sitemap_index.xml` no longer lands on the canonical index — the second "
        "convention a crawler probes now 404s (#11615); _redirects rows: "
        f"{sorted(k for k in rules if 'sitemap' in k)}")
    assert "/sitemap.xml" not in rules, (
        "`/sitemap.xml` is a REAL static file (#11615), so redirecting it away is the "
        "404 the index guard exists to prevent")


def test_the_sitemap_index_is_a_same_host_index() -> None:
    """`/sitemap.xml` exists, is an INDEX, and names only documents on its own host.

    #11615: a 404 at `premiselabs.co/sitemap.xml` — the first path every crawler and
    Search Console box probes. #11623: an index naming children on other subdomains,
    which sitemaps.org forbids for an index file ("can only specify Sitemaps that are
    found on the same site as the Sitemap index file"), so a crawler discards it.
    """
    assert SITEMAP_INDEX.is_file(), (
        "website/sitemap.xml is missing — https://premiselabs.co/sitemap.xml answers 404, "
        "which is the first path every crawler, SEO tool and Search Console box probes "
        "(#11615)")

    assert _sitemap_root_tag(SITEMAP_INDEX) == f"{SITEMAP_NS}sitemapindex", (
        f"website/sitemap.xml is a {_sitemap_root_tag(SITEMAP_INDEX)} — the conventional "
        "entry point must be a <sitemapindex> so it can advertise every child sitemap "
        "without one host claiming another's URLs")

    # The ONE marketing host, READ from the middleware rather than restated: a copy
    # that drifts from the host the pages are served on is the #11623 defect itself.
    code = "\n".join(
        line
        for line in _read(WEBSITE / "functions" / "_middleware.ts").splitlines()
        if not line.lstrip().startswith("//")
    )
    origin = re.search(r'const COMPANY_ORIGIN = "(https://[^"]+)"', code)
    assert origin, (
        "_middleware.ts no longer declares `const COMPANY_ORIGIN = \"https://…\"` — "
        "re-derive the host this index must advertise")
    own_host = urlparse(origin.group(1)).netloc

    locs = _xml_locs(SITEMAP_INDEX)
    assert locs, "the sitemap index advertises nothing"
    for loc in locs:
        parsed = urlparse(loc)
        assert parsed.scheme == "https", f"{loc} is not https"
        assert parsed.netloc in SITE_HOSTS, (
            f"{loc} is on {parsed.netloc}, which is not a host this project serves "
            f"({sorted(SITE_HOSTS)})")
        assert parsed.netloc == own_host, (
            f"{loc} is on {parsed.netloc} but the index is served from {own_host} — an "
            "index may only name sitemaps on its own site, or a crawler discards it "
            "whole (#11623)")


def test_every_served_sitemap_is_advertised_and_every_advertised_one_exists() -> None:
    """The crawler graph is closed in BOTH directions, over a tree-derived population.

    One direction alone is vacuous. `advertised ⊆ served` without `served ⊆
    advertised` leaves a sitemap no crawler is ever told about (the #11615 defect with
    its halves swapped); `served ⊆ advertised` measured against the index's own
    children is tautological, so the reachability closure is seeded from `robots.txt`
    and the tree is walked independently.
    """
    reachable = _advertised_sitemaps()
    assert reachable, "robots.txt advertises no sitemap at all"

    # ---- an advertised sitemap must have a file or a Function behind it.
    app_robots = WEBSITE / "apps" / "dashboard" / "public" / "robots.txt"
    advertised = set(reachable)
    if app_robots.is_file():
        # The app origin ships its own robots.txt in a separate Pages project; its
        # sitemap lives in that project's `public/`. Dropping this arm would let a
        # robots.txt that advertises a 404 stay green.
        advertised |= set(_robots_sitemap_urls(app_robots))
    dead = [url for url in sorted(advertised) if _sitemap_file_for(url) is None]
    assert not dead, (
        f"an advertised sitemap has no file or Function behind it: {dead}. A crawler "
        "that reads robots.txt follows the index and its children, and a dead <loc> "
        "is discarded with everything else in that file")

    # ---- and every sitemap this tree SERVES must be reachable from robots.txt.
    own_host = urlparse(re.search(
        r'const COMPANY_ORIGIN = "(https://[^"]+)"',
        _read(WEBSITE / "functions" / "_middleware.ts"),
    ).group(1)).netloc
    reachable_pairs = {
        (urlparse(url).netloc, urlparse(url).path or "/") for url in reachable
    }
    served_pairs = {(own_host, f"/{path.name}") for path in _published_sitemaps(WEBSITE)}
    served_pairs |= {(own_host, path) for path in _function_sitemap_paths()}
    # The index itself is advertisement, not a child — but it must be reachable too,
    # or a crawler that reads robots.txt cannot start.
    served_pairs.add((own_host, f"/{SITEMAP_INDEX.name}"))
    invisible = sorted(served_pairs - reachable_pairs)
    assert not invisible, (
        f"sitemap(s) this tree serves but no crawler is led to: {invisible}. A sitemap "
        "that exists but is advertised by nothing is invisible — the other half of "
        "#11615. Advertise it from robots.txt, name it as a child of the index "
        "robots.txt advertises, or delete it")


def _resolve_page(path: str) -> Path | str | None:
    """The document a sitemap `<loc>` path is SERVED from, or None if nothing serves it.

    `/` is the marketing root; `/tortoise` is `product.html` and `/tortoise/<page>` is
    `website/<page>.html` (the product prefix is a URL segment, not a directory —
    `#11762`); anything else is a sibling `website/<name>.html`, a directory index, or a
    Pages Function. A path that resolves to none of them is a `<loc>` a crawler follows
    into a 404.
    """
    if path in ("", "/"):
        return WEBSITE / "index.html"
    parts = [p for p in path.strip("/").split("/") if p]
    if parts and parts[0] == "tortoise":
        if len(parts) == 1:
            return WEBSITE / "product.html"
        parts = parts[1:]
    for candidate in (
        WEBSITE.joinpath(*parts).with_suffix(".html"),
        WEBSITE.joinpath(*parts) / "index.html",
    ):
        if candidate.is_file():
            return candidate
    if _function_serves("/" + "/".join(parts)):
        return "function"
    return None


def test_no_sitemap_advertises_a_page_that_does_not_exist() -> None:
    """Every `<loc>` in a `<urlset>` must resolve to a document this tree serves.

    This is the arm `tests/test_website_docs_consistency.py` held as
    `test_no_sitemap_advertises_a_page_that_is_deleted_or_noindex` (cited by
    `tests/test_website_static.py`'s sitemap test), kept because it is the one sitemap
    failure a reader of the pages never sees: delete or rename a page, leave its `<loc>`,
    and a crawler is sent to a URL that answers 404 while every page still renders.
    """
    problems: list[str] = []
    checked = 0
    for sitemap in _published_sitemaps(WEBSITE):
        if _sitemap_root_tag(sitemap) != f"{SITEMAP_NS}urlset":
            continue
        for loc in _xml_locs(sitemap):
            checked += 1
            path = urlparse(loc).path
            if _resolve_page(path) is None:
                problems.append(f"{sitemap.name}: {loc}")
    assert checked, (
        "no `<urlset>` loc was checked at all — the walk found no sitemap document, so this "
        "test would pass on an empty tree. A population of zero is a broken walk, not a green")
    assert not problems, (
        "sitemap(s) advertising a URL this tree does not serve: "
        + ", ".join(problems)
        + ". A <loc> for a deleted or renamed page sends every crawler to a 404 — "
        "drop the <loc> (and the page's decision to be indexed) together."
    )
