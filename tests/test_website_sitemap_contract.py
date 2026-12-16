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

The `<loc>` arms are one test per property — a loc must resolve AND be on a served
host AND belong to a page that lets a crawler index it, it must be the page's
CANONICAL URL, and the reverse direction (an indexable page in no sitemap) is its
own walk. `#14948` wave 2 deleted the 9,426-line suite these came from and kept only
the first half; a fresh-context reviewer measured four mutations that the kept half
let through (`noindex` page, foreign host, `/docs` instead of `/tortoise/docs`, a
page dropped from every sitemap), so they are restored here at one grain each.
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
REDIRECTS = WEBSITE / "_redirects"
MIDDLEWARE = WEBSITE / "functions" / "_middleware.ts"
SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
SITEMAP_ROOT_ELEMENTS = frozenset({"urlset", "sitemapindex"})

#: The sentinel `_document_for_loc` answers for a route a Pages Function serves: the URL
#: IS served, but there is no file to read, so its canonical form and its `noindex` meta
#: are not in this tree's static population.
FUNCTION_SERVED = "function"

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
    own_host = urlparse(_company_origin()).netloc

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
    own_host = urlparse(_company_origin()).netloc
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


def _middleware_code() -> str:
    """`functions/_middleware.ts` with its `//` line comments dropped.

    ⛔ COMMENTS ARE DROPPED BEFORE ANY MATCH, so a commented-out declaration cannot
    satisfy a pin and a documented example cannot be read as the live one — the
    discipline the deleted suite applied to this same file after a substring probe
    stayed green when two host branches were SWAPPED (both document names appear in
    the comments).
    """
    return "\n".join(
        line for line in _read(MIDDLEWARE).splitlines()
        if not line.lstrip().startswith("//")
    )


def _middleware_set(name: str) -> set[str]:
    """The string members of `const NAME = new Set([...])` in the middleware.

    Derived, never restated: the middleware is the ONE owner of which pages it serves
    under the product prefix and which root files it 301s off the retired host, so a
    copy here would be a second owner of that fact.
    """
    literal = re.search(rf"const {name} = new Set\(\[(.*?)\]\)", _middleware_code(), re.S)
    assert literal, (
        f"`_middleware.ts` no longer declares `const {name} = new Set([...])` — this "
        "file derives its subject from that declaration, so re-derive it by hand rather "
        "than letting the pins below pass over an empty set")
    return set(re.findall(r'"([^"]+)"', literal.group(1)))


def _company_origin() -> str:
    """The ONE marketing host, READ from the middleware rather than restated.

    A copy that drifts from the host the pages are served on IS the #11623 defect.
    """
    origin = re.search(r'const COMPANY_ORIGIN = "(https://[^"]+)"', _middleware_code())
    assert origin, (
        "`_middleware.ts` no longer declares `const COMPANY_ORIGIN = \"https://…\"` — "
        "re-derive the host every sitemap advertisement must sit on")
    return origin.group(1)


def _product_prefix() -> str:
    """`/tortoise` — the URL segment the product pages are served under (#11762)."""
    prefix = re.search(r'const PRODUCT_PREFIX = "(/[^"]+)"', _middleware_code())
    assert prefix, (
        "`_middleware.ts` no longer declares `const PRODUCT_PREFIX = \"/…\"` — the "
        "product URLs a <loc> may name cannot be derived")
    return prefix.group(1)


def _product_page_names() -> frozenset[str]:
    """The page names the middleware serves UNDER the product prefix.

    `PRODUCT_PAGES` lists both spellings of every page (`/docs` and `/docs.html`), and
    the prefix is a URL SEGMENT, not a directory mirror: the middleware 404s every name
    outside this set, so `/tortoise/privacy` is a dead URL even though
    `website/privacy.html` exists (measured live 2026-11-12: `/privacy` → 200,
    `/tortoise/privacy` → 404).
    """
    prefix = _product_prefix()
    names = {
        member.lstrip("/").removesuffix(".html")
        for member in _middleware_set("PRODUCT_PAGES")
    }
    assert names, (
        f"`PRODUCT_PAGES` names no page under `{prefix}` — the gate below would then "
        "refuse every product <loc> instead of grading it")
    return frozenset(names)


def _is_noindex(html: str) -> bool:
    """True when the document declares `<meta name="robots" … noindex>`.

    A page that refuses indexing must not be advertised: the sitemap would tell a
    crawler the page exists while the page tells it to ignore the page.

    Blind spot, stated rather than hidden: this reads the DOCUMENT only. A page
    noindexed by an `X-Robots-Tag` header (`website/_headers`) rather than a meta tag
    would be missed by this predicate — no page does that today, and the moment one
    does, the adoption of that header is where the arm has to be widened.
    """
    for tag in re.finditer(r"<meta\s[^>]*>", html, re.I):
        raw = tag.group(0)
        # ⛔ ANY ATTRIBUTE ORDER OR QUOTING: `<meta content="noindex" name="robots">`
        # is as valid as the name-first form, and missing it silently left a noindexed
        # page inside the guard's scope (review finding, #3962).
        if "noindex" in raw.lower() and re.search(
            r"""name\s*=\s*["']?robots["']?""", raw, re.I
        ):
            return True
    return False


def _redirect_rows(path: Path = REDIRECTS) -> dict[str, str]:
    """`website/_redirects` as `source -> target`, trailing slashes stripped.

    The rules Pages evaluates BEFORE it looks for an asset, which is why a row naming a
    real file still wins over that file (`test_the_sitemap_index_alias_redirects`).
    """
    rows: dict[str, str] = {}
    for raw in _read(path).splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        rows[parts[0].rstrip("/") or "/"] = parts[1].rstrip("/") or "/"
    return rows


def _redirect_source_matches(source: str, path: str) -> bool:
    """True when a `_redirects` SOURCE pattern matches `path`.

    ⛔ SPLATS AND PLACEHOLDERS, not exact keys: Pages matches `*` (and `:name`) in a source
    and follows a rule BEFORE the asset, so an exact-key read of the file cannot see the row
    that matters. Measured (round-3 review): appending `/sitemap*  /index.html  301` left an
    exact-key guard green while the conventional sitemap path was 301'd off the real file —
    #11615 restored, with every sitemap assertion still passing.
    """
    # ⛔ ESCAPE FIRST, then translate: escaping after the substitution would escape the
    # regex it just inserted, and `/sitemap:x` would match nothing (measured, round-3 review).
    pattern = re.escape(source)
    pattern = re.sub(r":[A-Za-z_]\w*", "[^/]+", pattern)
    return re.fullmatch(pattern.replace(r"\*", ".*"), path) is not None


def _document_for_loc(url: str) -> Path | str | None:
    """What a page `<loc>` points at, resolved the way Pages serves it.

    Three answers, and the DIFFERENCE between the last two is the point: a `Path` is a
    document this tree holds, the string `FUNCTION_SERVED` is a route a Pages Function
    answers (there is no file to read, so no canonical form and no `noindex` meta to
    check), and `None` is a `<loc>` a crawler follows into a 404.

    Unlike a path-only resolution this is HOST-aware (the middleware rewrites `/` to a
    DIFFERENT document per host) and MIDDLEWARE-gated (`/tortoise/<page>` resolves only
    for a name in `PRODUCT_PAGES`). Both halves are load-bearing: a path-only walk read
    `/tortoise/privacy` — a live 404 — as `website/privacy.html`, the false PASS the
    prefix gate exists to close. ⛔ Dropping the FUNCTION branch instead is a FALSE RED
    the other way: `/blog` is served by `website/functions/blog/[[path]].ts`, so a
    `<loc>` for it is a live 200 that a document-only resolver calls "no document in the
    served tree" (measured round-2 review; no urlset advertises one today, which is why
    it was latent rather than red).
    """
    parsed = urlparse(url)
    path = parsed.path
    if path in ("", "/"):
        # `/` is a different document per host; the mapping mirrors the middleware's
        # host-root rewrite, and a host with no entry serves no document at `/`.
        name = {
            "premiselabs.co": "index.html",
            "tortoise.premiselabs.co": "product.html",
        }.get(parsed.netloc)
        candidate = WEBSITE / name if name else None
        return candidate if candidate and candidate.is_file() else None
    parts = [p for p in path.strip("/").split("/") if p]
    prefix = _product_prefix().strip("/")
    if parts and parts[0] == prefix:
        rest = parts[1:]
        if not rest:
            return WEBSITE / "product.html"
        # The prefix is gated by the MIDDLEWARE, not by the filesystem: every name
        # outside `PRODUCT_PAGES` is a 404 however many files sit beside it.
        if f"/{rest[0]}" not in _middleware_set("PRODUCT_PAGES"):
            return None
        parts = rest
    for candidate in (
        WEBSITE.joinpath(*parts).with_suffix(".html"),
        WEBSITE.joinpath(*parts) / "index.html",
    ):
        if candidate.is_file():
            return candidate
    if _function_serves("/" + "/".join(parts)):
        return FUNCTION_SERVED
    return None


def _canonical_page_url(document: Path) -> str:
    """The ONE URL this project serves `document` at — the canonical form (#11762).

    Derived from the middleware's own sets (`PRODUCT_PAGES`, `PRODUCT_PREFIX`,
    `COMPANY_ORIGIN`) rather than from a second table, so it cannot describe a map that
    does not exist. The legal pages that govern the BUSINESS have no product entry and
    fall through to the company root, which is where `LEGAL_AT_ROOT` keeps them.
    """
    name = document.stem
    prefix = _product_prefix()
    if name == "index":
        path = "/"
    elif name == "product":
        path = prefix
    elif name in _product_page_names():
        path = f"{prefix}/{name}"
    else:
        path = f"/{name}"
    return f"{_company_origin()}{path}"


def test_no_sitemap_advertises_a_page_that_does_not_exist() -> None:
    """Every `<loc>` in a `<urlset>` must sit on a served host, resolve, and be indexable.

    The arm `tests/test_website_docs_consistency.py` held as
    `test_no_sitemap_advertises_a_page_that_is_deleted_or_noindex` (cited by
    `tests/test_website_static.py`'s sitemap test). Three failures live here, and each
    one is a page's fate contradicting its advertisement:

    * a `<loc>` for a DELETED or RENAMED page — a crawler is sent to a 404 while every
      page still renders;
    * a `<loc>` for a page that declares `noindex` — the sitemap asks for an index the
      page refuses;
    * a `<loc>` on a host this project does not serve — a path-only resolution reads it
      as live, so a foreign-host `<loc>` passed 71/71 before the deleted suite added the
      host arm (measured).
    """
    problems: list[str] = []
    checked = 0
    for sitemap in _published_sitemaps(WEBSITE):
        if _sitemap_root_tag(sitemap) != f"{SITEMAP_NS}urlset":
            continue
        for loc in _xml_locs(sitemap):
            checked += 1
            netloc = urlparse(loc).netloc
            if netloc not in SITE_HOSTS:
                problems.append(
                    f"{sitemap.name}: {loc} — {netloc} is not a host this project serves "
                    f"({sorted(SITE_HOSTS)}), so the URL is unfetchable from that sitemap")
                continue
            document = _document_for_loc(loc)
            if document is None:
                problems.append(f"{sitemap.name}: {loc} — no document in the served tree")
                continue
            if isinstance(document, Path) and document.suffix == ".html" and _is_noindex(
                _read(document)
            ):
                problems.append(
                    f"{sitemap.name}: {loc} — {document.name} declares noindex, so the "
                    "sitemap asks a crawler to index a page that refuses indexing")
    assert checked, (
        "no `<urlset>` loc was checked at all — the walk found no sitemap document, so this "
        "test would pass on an empty tree. A population of zero is a broken walk, not a green")
    assert not problems, (
        "sitemap(s) advertising a URL this tree does not serve, or does not let a crawler "
        "index:\n  " + "\n  ".join(problems)
        + "\nDrop the <loc> (and the page's decision to be indexed) together."
    )


def test_every_page_loc_is_the_canonical_url_for_its_document() -> None:
    """A page `<loc>` must be the URL the page is CANONICAL at, not merely one that resolves.

    ⛔ "RESOLVES" AND "IS CANONICAL" ARE DIFFERENT PROPERTIES, and every other walk here
    asserts only the first. Measured in the deleted suite: replacing
    `https://premiselabs.co/tortoise/docs` with `https://premiselabs.co/docs` — a live 301
    onto the canonical form — left the whole suite green, while `sitemap-product.xml`'s own
    header says every `<loc>` is "the URL that answers 200". Submitting redirects is what
    people read as a migration error, which is exactly the defect #11766 removes for the
    retired host; it must not be re-introducible for the forms the move CREATED.

    The canonical form is derived (`_canonical_page_url`), so this stays a property rather
    than a list: `/docs` and `/docs.html` on the company host, a trailing slash, or
    `/tortoise/privacy` (a 404) all red, and a NEW page is held to it without editing here.
    """
    problems: list[str] = []
    for sitemap in _published_sitemaps(WEBSITE):
        if _sitemap_root_tag(sitemap) != f"{SITEMAP_NS}urlset":
            continue
        for loc in _xml_locs(sitemap):
            document = _document_for_loc(loc)
            if not isinstance(document, Path):
                # A dead <loc> is `test_no_sitemap_advertises_a_page_that_does_not_exist`'s
                # subject, and a Function-served path has no file whose canonical form this
                # could read — reporting either here would name one defect twice, or name a
                # defect that is not one.
                continue
            canonical = _canonical_page_url(document)
            if loc != canonical:
                problems.append(
                    f"{sitemap.name}: {loc} resolves to {document.name}, whose canonical "
                    f"URL is {canonical}")
    assert not problems, "\n".join(problems) + (
        "\nA <loc> that redirects teaches a crawler the canonical URL moved. Name the URL "
        "that ANSWERS 200")


def _indexable_pages() -> list[Path]:
    """The public, indexable, served pages — DERIVED from disk, never listed.

    In scope = public AND indexable AND served. A page declares itself out by:

      * `<meta name="robots" content="noindex…">` — `404.html`,
        `design-partners-intro.html`, `investors.html`;
      * its own clean route handing off to a DIFFERENT document in `website/_redirects`.
        ⛔ That filter excludes NOTHING on this tree today, and the docstring says so rather
        than implying a live case: the row it was written for (`/signin` → `/auth`) has no
        `website/signin.html` any more (deleted in #4104), and every remaining root page's
        `_redirects` rows 301 its `.html`/trailing-slash FORMS onto its own clean route, not
        onto a different document. The clause is kept because it is the rule a page added
        later is held to, not because a page depends on it now.

    Derivation (not enumeration) is the point: a page added later is covered WITHOUT
    editing a list, so it cannot be forgotten the way the blog was.

    ⛔ Deliberately NOT excluded: `docs.html` / `faq.html` / `self-hosted.html` /
    `security.html` / `license.html` — and the reason is NOT "their clean route is not
    redirected": it IS. `functions/_middleware.ts` 301s every `PRODUCT_PAGES` member on the
    company host onto `COMPANY_ORIGIN + PRODUCT_PREFIX + …` (`/docs` → `/tortoise/docs`),
    and that handoff lands on the page's own CANONICAL URL — which is where its `<loc>`
    points. The filter below reads `website/_redirects` only, never the middleware, so it
    cannot see that row at all. The rule is therefore "a `_redirects` row sends my clean
    route to a DIFFERENT document", not "my route is redirected somewhere" (round-3
    review: the earlier wording asserted the clean routes were not redirected, which is
    false of the middleware, and a maintainer applying it to a new page would derive the
    wrong set).
    """
    rows = _redirect_rows()
    pages: list[Path] = []
    for page in sorted(WEBSITE.glob("*.html")):
        if _is_noindex(_read(page)):
            continue
        route = f"/{page.stem}"
        if rows.get(route, route) != route:
            continue
        pages.append(page)
    return pages


def test_every_indexable_page_appears_in_a_sitemap() -> None:
    """...and the other direction: an indexable page with no `<loc>` is invisible.

    A crawler only finds a page that is linked or advertised, so deleting a page's
    `<loc>` while leaving the page serves nobody: the page renders, is indexable, and is
    named nowhere. The deleted suite held this as
    `test_every_in_scope_page_appears_in_a_sitemap`.

    The page set is DERIVED (`_indexable_pages`), so a page added later is held to this
    without editing a list; the advertised side is the same `<urlset>` walk the other
    arms use, and the population is asserted non-empty because a walk that found nothing
    would pass on an empty tree.
    """
    pages = _indexable_pages()
    assert pages, (
        "no indexable page was derived at all — the walk found no `website/*.html` "
        "document, so this test would pass on an empty tree")
    advertised = {
        document.resolve()
        for sitemap in _published_sitemaps(WEBSITE)
        if _sitemap_root_tag(sitemap) == f"{SITEMAP_NS}urlset"
        for loc in _xml_locs(sitemap)
        for document in (_document_for_loc(loc),)
        if isinstance(document, Path)
    }
    missing = [page.name for page in pages if page.resolve() not in advertised]
    assert not missing, (
        f"indexable page(s) in no sitemap: {missing}. A crawler only finds a page that is "
        "linked or advertised; add them to the sitemap for their host")


def test_the_sitemap_index_alias_redirects() -> None:
    """/sitemap_index.xml is the other convention a tool probes (Yoast, most auditors).

    And `/sitemap.xml` must NOT itself be a redirect SOURCE. `website/_redirects` rows are
    evaluated BEFORE the static asset is looked up — Cloudflare Pages' own rule is
    "redirects are always followed, regardless of whether or not an asset matches the
    incoming request" — so a row like `/sitemap.xml  /index.html  301` would keep every
    other assertion here green while sending the conventional path away: #11615's 404,
    restored, with the guard that exists to catch it silent. The alias row is in the tree
    today (`website/_redirects`, #11615/#11766); what was missing after `#14948` wave 2
    was any test READING that file. ⛔ The e2e layer provably cannot catch its removal:
    `tests/e2e/test_blog.py` FOLLOWS redirects by design ("a 301 onto a sitemap document
    is accepted"), so a row directing the conventional path away keeps every remaining
    sitemap assertion green — which is why the tree side asserts both directions here.
    ⛔ ONE arm, not two: an exact-key version of this assertion lived at
    `test_the_other_conventional_entry_point_redirects_to_the_index` and was folded into
    this one on the `#15805` rebase, because an exact-key dict cannot see a SPLAT source
    (`/sitemap*`) and two tests over one rule is how a splat blind spot survives.
    """
    rows = _redirect_rows()
    assert rows.get("/sitemap_index.xml") == "/sitemap.xml", (
        "website/_redirects must send /sitemap_index.xml to /sitemap.xml — otherwise the "
        "second-most-probed sitemap path is a 404 (#11615)")
    stealing = sorted(
        source for source in rows if _redirect_source_matches(source, "/sitemap.xml"))
    assert not stealing, (
        "website/_redirects sends /sitemap.xml away via "
        f"{[(source, rows[source]) for source in stealing]}. Pages follows a _redirects row "
        "BEFORE serving the matching asset, so the conventional sitemap path would 301 off "
        "the real file and #11615 is back — drop the row; the index is a static file at the "
        "site root. ⛔ The source is matched as a PATTERN (`*`, `:name`), because a splat row "
        "is the same defect spelled shorter")


def test_the_retired_hosts_crawler_surface_covers_every_sitemap_in_the_tree() -> None:
    """#11766: `CRAWLER_SURFACE` must name EVERY sitemap this tree serves, or the fix decays.

    The middleware 301s the retired host's `robots.txt` and sitemaps so there is exactly
    ONE host a crawler can read an index from. That set is HAND-KEPT, and a hand-kept list
    is how the defect it fixes comes back: add `website/sitemap-events.xml` and name it in
    the index (which the tree-side guards REQUIRE — they red otherwise), and the new file
    is still SERVED as a 200 on the retired host, listing URLs on `premiselabs.co` —
    #11623 verbatim, one added file away.

    So the set is compared with the POPULATION rather than trusted: `robots.txt`, the
    index, and every sitemap document `_published_sitemaps` derives from the tree. Both
    directions are asserted — a missing entry reds (the decay above), and an entry for a
    file that does not exist reds too (a 301 onto a 404).

    ⛔ THIS HALF IS THE STATIC POPULATION ONLY — every root file. A sitemap can also be a
    Pages FUNCTION (`/blog/sitemap.xml` is `functions/blog/sitemap.xml.ts`), which no
    literal in the middleware enumerates and this list cannot see; that half is covered
    BEHAVIOURALLY in `tests/test_middleware_host_consolidation.mjs`, whose crawler rows
    are derived from the tree (`CRAWLER_ASSETS` + `FUNCTION_SITEMAPS`, both found by root
    element) and assert a one-hop 301 per served path. ⛔ That suite is blind in the
    DELETION direction (measured 2026-11-12: deleting `website/sitemap-product.xml`
    leaves it `pass 1, fail 0`, because the row disappears together with the file), which
    is exactly the half this pin closes from the tree side. The two are complements, not
    duplicates: neither one is "the only witness".
    """
    declared = _middleware_set("CRAWLER_SURFACE")
    served = {"/robots.txt", f"/{SITEMAP_INDEX.name}"}
    served |= {f"/{path.name}" for path in _published_sitemaps(WEBSITE)}
    # Agent-native discovery root files (#15902) are served from the same Pages
    # project root and must also 301 off the retired host in one hop.
    served |= {
        f"/{rel}"
        for rel in ("llms.txt", "llms-full.txt", "setup.md", ".well-known/mcp.json")
        if (WEBSITE / rel).is_file()
    }
    assert declared == served, (
        "CRAWLER_SURFACE and the sitemaps this tree serves disagree — "
        f"served but not 301'd off the retired host: {sorted(served - declared)}; "
        f"301'd but not served (a 301 onto a 404): {sorted(declared - served)}. "
        "A sitemap reachable as a 200 on the retired host names URLs on the marketing "
        "host, which the Sitemaps protocol forbids for an index (#11623/#11766)")
