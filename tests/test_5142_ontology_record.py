"""Document identity, format and versioned provenance (ONTOLOGY §§4.4, 4.6)."""


def test_document_revisions_keep_their_own_identity_and_versioned_provenance(sdk_factory):
    """A corpus Source and the document it produced retain independent versions."""
    sdk = sdk_factory()
    proj = sdk._get_proj()
    url = "corpus://project/strategy.md"
    owner = sdk.register_source(url, "github_issue", contentHash="original")["id"]
    document = dict(type="DocumentCreated", id="doc_strategy.md", source_url=url,
                    document_kind="brief", format="markdown", suppress_embedding=True)

    def versions():
        return proj.g.ro_query(
            "MATCH (s:Source)-[r:references]->(d:Source) "
            "RETURN s.id,s.sourceKind,s.contentHash,r.sourceVersion,d.id,d.sourceKind,"
            "d.documentKind,d.format,d.contentHash,d.version,d.ingestedAt"
        ).result_set

    proj.apply(dict(document, content_hash="first"))
    rows = versions()
    assert len(rows) == 1
    first_seen = rows[0][-1]
    assert first_seen
    expected = [owner, "github_issue", "original", "original", "doc_strategy.md", "document", "brief", "markdown"]
    assert rows == [[*expected, "first", 1, first_seen]]
    proj.apply(dict(document, content_hash="second"))
    proj.apply(dict(document, title="Revised"))
    assert versions() == [[*expected, "second", 2, first_seen]]
