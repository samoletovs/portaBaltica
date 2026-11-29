"""The index shape must satisfy the frontend's type guard.

``ArticleIndex`` is the only thing the browser ever reads. Its shape is fixed by
``ArticleSummary`` in ``src/news-types.ts`` and enforced at render time by
``isRenderableSummary`` in ``src/news-api.ts``, which silently drops entries it
does not recognise.

Silently is the problem. When the index carried a flat ``byline`` string instead
of a ``persona`` object, everything downstream reported success: the pipeline
published, the blob served 200, CORS passed, the browser fetched it — and the
front page said "Nothing to report yet today" because its only article failed
the guard and was filtered out. No error anywhere.

These tests reimplement that guard against real published articles, so the
server side fails loudly the moment the two drift apart again.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import re
from typing import Any, Mapping

import pytest

SLUG = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

#: Mirrors ``SHOWABLE_STATUSES`` in ``src/news-api.ts`` and
#: ``SYNDICATABLE_STATUSES`` in ``api/shared/newsroom.js``. Three surfaces read
#: this index and the rule has to be the same on all of them.
SHOWABLE_STATUSES = ("published", "corrected")


def is_renderable_summary(value: Any) -> bool:
    """Port of ``isRenderableSummary`` from src/news-api.ts.

    Kept deliberately literal rather than tidied, so a reader can diff the two
    by eye.
    """
    if not isinstance(value, Mapping):
        return False

    slug = value.get("slug")
    headline = value.get("headline")
    section = value.get("section")
    tier = value.get("tier")

    if not isinstance(slug, str) or not SLUG.match(slug):
        return False
    if not isinstance(headline, str) or not headline:
        return False
    if not isinstance(section, str):
        return False
    if tier not in ("A", "B", "C"):
        return False

    # An allow list, so an unrecognised state is withheld rather than shown.
    # Skipped when absent: entries written before the field existed are
    # servable and must not vanish.
    status = value.get("status")
    if isinstance(status, str) and status not in SHOWABLE_STATUSES:
        return False

    if tier == "A":
        persona = value.get("persona")
        if not isinstance(persona, Mapping):
            return False
        name = persona.get("name")
        if not isinstance(name, str) or not name:
            return False

    if tier in ("B", "C"):
        syndicated = value.get("syndicated")
        if not isinstance(syndicated, Mapping):
            return False
        for key in ("attribution", "original_url"):
            item = syndicated.get(key)
            if not isinstance(item, str) or not item:
                return False

    return True


def tier_a_entry(**overrides: Any) -> dict[str, Any]:
    entry = {
        "id": "01M0SX2DPNN1G0K38FGP4M7ZTZ",
        "slug": "estonia-s-unemployment-rate-at-6-6-in-june-2026-aae775",
        "tier": "A",
        "section": "labour",
        "headline": "Estonia's Unemployment Rate at 6.6% in June 2026",
        "dek": "Below the four-year average for this point in the year.",
        "persona": {
            "id": "nida",
            "name": "Ilze Nida",
            "beat": "Economy & Labour",
            "byline": "Ilze Nida · AI correspondent, Economy & Labour",
        },
        "syndicated": None,
        "published_at": "2026-08-24T12:48:57Z",
        "countries": ["EE"],
    }
    entry.update(overrides)
    return entry


class TestTheFrontendCanRenderWhatWePublish:
    def test_a_tier_a_entry_is_renderable(self) -> None:
        assert is_renderable_summary(tier_a_entry())

    def test_a_flat_byline_is_not_renderable(self) -> None:
        """The exact regression that emptied the front page.

        This is what the index used to emit. It reads perfectly well to a
        human and is invisible to every server-side check.
        """
        broken = tier_a_entry()
        broken.pop("persona")
        broken["byline"] = "Ilze Nida · AI correspondent, Economy & Labour"
        assert not is_renderable_summary(broken)

    def test_a_persona_without_a_name_is_not_renderable(self) -> None:
        assert not is_renderable_summary(
            tier_a_entry(persona={"id": "nida", "byline": "Ilze Nida · AI correspondent"})
        )

    def test_a_tier_c_entry_needs_a_syndicated_object(self) -> None:
        card = tier_a_entry(tier="C", persona=None)
        card["syndicated"] = None
        assert not is_renderable_summary(card)

    def test_a_tier_c_entry_with_attribution_and_url_is_renderable(self) -> None:
        card = tier_a_entry(tier="C", persona=None)
        card["syndicated"] = {
            "attribution": "ERR News",
            "original_url": "https://news.err.ee/123456/example",
            "snippet": "The Riigikogu began its first reading on Tuesday.",
        }
        assert is_renderable_summary(card)

    def test_a_flat_attribution_is_not_renderable(self) -> None:
        card = tier_a_entry(tier="C", persona=None)
        card["syndicated"] = None
        card["attribution"] = "ERR News"
        assert not is_renderable_summary(card)

    @pytest.mark.parametrize(
        "bad_slug", ["Estonia-Unemployment", "estonia_unemployment", "", "a--b"]
    )
    def test_slugs_must_match_the_frontend_pattern(self, bad_slug: str) -> None:
        assert not is_renderable_summary(tier_a_entry(slug=bad_slug))


class TestTheWriterProducesThatShape:
    """Runs the real index writer, not a hand-built fixture."""

    def test_write_index_emits_renderable_entries(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("BLOB_ACCOUNT_URL", raising=False)
        monkeypatch.delenv("NEWSROOM_STORAGE_ACCOUNT_URL", raising=False)

        import asyncio
        import importlib

        import newsroom.pipeline.config as config
        importlib.reload(config)
        import newsroom.pipeline.publish as publish
        importlib.reload(publish)

        from newsroom.pipeline.models import Article

        article = Article(
            id="01M0SX2DPNN1G0K38FGP4M7ZTZ",
            slug="estonia-s-unemployment-rate-at-6-6-in-june-2026-aae775",
            tier="A",
            status="published",
            section="labour",
            headline="Estonia's Unemployment Rate at 6.6% in June 2026",
            dek="Below the four-year average for this point in the year.",
            body=[],
            persona={
                "id": "nida",
                "name": "Ilze Nida",
                "beat": "Economy & Labour",
                "byline": "Ilze Nida · AI correspondent, Economy & Labour",
            },
            provenance={
                "sources": [{"source_id": "eurostat", "retrieved_at": "2026-08-24T00:00:00Z"}],
                "generated_at": "2026-08-24T00:00:00Z",
                "validator": {"passed": True, "checked_at": "2026-08-24T00:00:00Z", "checks": []},
            },
            created_at="2026-08-24T00:00:00Z",
            published_at="2026-08-24T00:00:00Z",
            countries=["EE"],
        )

        store = publish.ArticleStore(local_dir=tmp_path)
        asyncio.run(store.write_index([article]))

        index_path = tmp_path / "index.json"
        assert index_path.exists(), "write_index wrote no index"
        payload = json.loads(index_path.read_text(encoding="utf-8"))

        assert payload["count"] == 1
        entry = payload["articles"][0]
        assert is_renderable_summary(entry), (
            "the real index writer emitted an entry the frontend will silently "
            f"drop: {entry!r}"
        )


# ── the guard the index has to feed ────────────────────────────────────────


class TestTheIndexCarriesTheStatusItsGuardsReadOn:
    """A filter on a field the data does not carry is not a filter.

    ``ourArticles`` in ``api/shared/newsroom.js`` withholds a retracted article
    from RSS and the sitemap, and ``isRenderableSummary`` does the same for the
    front page. Both read ``status`` off the INDEX ENTRY rather than the
    article, and index entries carried no such field -- so both guards read as
    protection in review and could never fire against a live index.

    This is the same defect as an invariant test whose corpus omits three
    detectors, and as a verification that reads back through the store it wrote
    to. It is the third instance today.
    """

    def _published(self, **overrides: Any):
        from newsroom.pipeline.models import Article, Block

        fields = dict(
            id="01M0SX2DPNN1G0K38FGP4M7ZTZ",
            slug="estonia-s-unemployment-rate-at-6-6-in-june-2026-aae775",
            tier="A",
            status="published",
            headline="Estonia's unemployment rate at 6.6% in June 2026",
            dek="Below the four-year average for this point in the year.",
            section="labour",
            persona={"id": "nida", "name": "Elza Kalnina", "byline": "Elza Kalnina, AI correspondent"},
            body=[Block(type="paragraph", text="The rate fell to 6.6%.")],
            provenance={
                "sources": [{"source_id": "eurostat", "retrieved_at": "2026-08-24T00:00:00Z"}],
                "generated_at": "2026-08-24T00:00:00Z",
                "validator": {"passed": True, "checked_at": "2026-08-24T00:00:00Z", "checks": []},
            },
            created_at="2026-08-24T00:00:00Z",
            published_at="2026-08-24T00:00:00Z",
            countries=["EE"],
        )
        fields.update(overrides)
        return Article(**fields)

    def _index(self, tmp_path, articles):
        from newsroom.pipeline import publish

        store = publish.ArticleStore(local_dir=tmp_path, account_url="")
        asyncio.run(store.write_index(articles))
        return json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))

    def _servable_payload(self, article):
        from newsroom.validator import CHECK_NAMES

        payload = article.to_json()
        payload["provenance"]["validator"]["checks"] = [
            {"name": name, "passed": True} for name in CHECK_NAMES
        ]
        return payload

    def test_the_entry_carries_a_status(self, tmp_path):
        """The one that matters. Without it both guards are inert."""
        payload = self._index(tmp_path, [self._published()])

        entry = payload["articles"][0]
        assert "status" in entry, (
            "index entries carry no status, so `ourArticles` and "
            "`isRenderableSummary` cannot withhold anything"
        )
        assert entry["status"] == "published"

    def test_tier_a_search_text_is_bounded_body_text(self, tmp_path):
        article = self._published(
            body=[
                {"type": "paragraph", "text": "A unique finding appears only in the article body."},
                {"type": "chart", "text": "Do not index this chart caption."},
                {"type": "quote", "text": "Do not index this quoted text."},
            ]
        )
        payload = self._index(tmp_path, [article])

        assert payload["articles"][0]["searchable_text"] == (
            "A unique finding appears only in the article body."
        )

    def _licensed_tier_b(self, **overrides):
        from newsroom.validator import CHECK_NAMES

        fields = dict(
            tier="B",
            persona=None,
            dek=None,
            body=[],
            syndicated={
                "source_id": "ec_presscorner",
                "attribution": "Source: European Commission",
                "original_url": "https://ec.europa.eu/commission/presscorner/detail/en/ip_26_1234",
                "snippet": "Do not index this snippet.",
                "full_text": "The licensed press release body.",
                "snippet_is_verbatim": True,
            },
            provenance={
                "sources": [
                    {"source_id": "ec_presscorner", "retrieved_at": "2026-08-24T00:00:00Z"}
                ],
                "generated_at": "2026-08-24T00:00:00Z",
                "validator": {
                    "passed": True,
                    "checked_at": "2026-08-24T00:00:00Z",
                    "checks": [{"name": name, "passed": True} for name in CHECK_NAMES],
                },
            },
        )
        fields.update(overrides)
        return self._published(**fields)

    def test_tier_b_search_text_uses_licensed_full_text_only(self, tmp_path):
        article = self._licensed_tier_b(
            body=[{"type": "paragraph", "text": "Do not use this instead."}],
        )
        payload = self._index(tmp_path, [article])

        assert payload["articles"][0]["searchable_text"] == "The licensed press release body."

    @pytest.mark.parametrize(
        "unauthorize",
        [
            pytest.param(
                lambda a: (
                    a.syndicated.update(
                        source_id="ecb_press", attribution="Source: European Central Bank"
                    ),
                    a.provenance.update(
                        sources=[{"source_id": "ecb_press", "retrieved_at": "2026-08-24T00:00:00Z"}]
                    ),
                ),
                id="research-only-source-is-never-republished",
            ),
            pytest.param(
                lambda a: a.syndicated.update(attribution="European Commission"),
                id="attribution-is-not-the-registered-one",
            ),
            pytest.param(
                lambda a: a.syndicated.update(snippet_is_verbatim=False),
                id="verbatim-copy-not-asserted",
            ),
            pytest.param(
                lambda a: a.provenance.update(
                    sources=[{"source_id": "eurostat", "retrieved_at": "2026-08-24T00:00:00Z"}]
                ),
                id="provenance-does-not-cite-the-source",
            ),
            pytest.param(
                lambda a: a.provenance["validator"].update(checks=[]),
                id="no-recorded-reproduction-checks",
            ),
            pytest.param(
                lambda a: next(
                    check
                    for check in a.provenance["validator"]["checks"]
                    if check["name"] == "snippet_verbatim"
                ).update(passed=False),
                id="full-text-not-byte-matched-to-the-archive",
            ),
        ],
    )
    def test_tier_b_full_text_without_licence_or_provenance_is_not_indexed(
        self, tmp_path, unauthorize
    ):
        article = self._licensed_tier_b()
        unauthorize(article)

        payload = self._index(tmp_path, [article])

        assert "searchable_text" not in payload["articles"][0]

    def test_backfill_drops_tier_b_text_the_registry_does_not_license(self, tmp_path):
        from newsroom.pipeline.publish import ArticleStore

        article = self._licensed_tier_b()
        article.syndicated.update(
            source_id="ecb_press", attribution="Source: European Central Bank"
        )
        article.provenance["sources"] = [
            {"source_id": "ecb_press", "retrieved_at": "2026-08-24T00:00:00Z"}
        ]
        store = ArticleStore(local_dir=tmp_path, account_url="")
        asyncio.run(store.write_published(article.slug, self._servable_payload(article)))
        (tmp_path / "index.json").write_text(
            json.dumps({
                "generated_at": article.created_at,
                "count": 1,
                "articles": [{
                    "slug": article.slug,
                    "tier": "B",
                    "published_at": article.published_at,
                    "searchable_text": "Previously indexed research-only text.",
                }],
            }),
            encoding="utf-8",
        )

        asyncio.run(store.write_index([]))

        payload = json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))
        assert "searchable_text" not in payload["articles"][0]

    def test_tier_b_search_text_requires_a_registered_tier_b_source(self, tmp_path):
        article = self._published(
            tier="B",
            persona=None,
            syndicated={
                "source_id": "eurostat",
                "attribution": "European Commission",
                "original_url": "https://commission.europa.eu/example",
                "full_text": "Do not index without a Tier B source licence.",
                "snippet_is_verbatim": True,
            },
        )

        payload = self._index(tmp_path, [article])

        assert "searchable_text" not in payload["articles"][0]

    def test_tier_c_search_text_is_omitted_and_tier_a_text_is_capped(self, tmp_path):
        tier_c = self._published(
            slug="tier-c-search-card",
            tier="C",
            persona=None,
            syndicated={
                "attribution": "ERR News",
                "original_url": "https://news.err.ee/private-path-term",
                "snippet": "A snippet-only search term.",
                "full_text": "A full-text-only search term.",
                "snippet_is_verbatim": True,
            },
        )
        tier_a = self._published(
            slug="tier-a-large-body",
            body=[{"type": "paragraph", "text": "x" * 5_000}],
        )

        payload = self._index(tmp_path, [tier_c, tier_a])
        entries = {entry["tier"]: entry for entry in payload["articles"]}

        assert "searchable_text" not in entries["C"]
        assert len(entries["A"]["searchable_text"]) == 4_000

    def test_existing_search_text_is_rebuilt_and_capped_from_published_article(self, tmp_path):
        from newsroom.pipeline.models import Block
        from newsroom.pipeline.publish import ArticleStore

        article = self._published(
            body=[Block(type="paragraph", text=f"Current published body. {'x' * 5_000}")]
        )
        store = ArticleStore(local_dir=tmp_path, account_url="")
        asyncio.run(store.write_published(article.slug, self._servable_payload(article)))
        (tmp_path / "index.json").write_text(
            json.dumps({
                "generated_at": article.created_at,
                "count": 1,
                "articles": [{
                    "slug": article.slug,
                    "tier": "A",
                    "published_at": article.published_at,
                    "searchable_text": "obsolete body text " * 1_000,
                }],
            }),
            encoding="utf-8",
        )

        asyncio.run(store.write_index([]))

        payload = json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))
        searchable_text = payload["articles"][0]["searchable_text"]
        assert len(searchable_text) == 4_000
        assert searchable_text.startswith("Current published body.")
        assert "obsolete body text" not in searchable_text

    def test_existing_search_text_tracks_a_changed_published_body(self, tmp_path):
        from newsroom.pipeline.models import Block
        from newsroom.pipeline.publish import ArticleStore

        article = self._published(
            body=[Block(type="paragraph", text="The updated published finding.")]
        )
        store = ArticleStore(local_dir=tmp_path, account_url="")
        asyncio.run(store.write_published(article.slug, self._servable_payload(article)))
        (tmp_path / "index.json").write_text(
            json.dumps({
                "generated_at": article.created_at,
                "count": 1,
                "articles": [{
                    "slug": article.slug,
                    "tier": "A",
                    "published_at": article.published_at,
                    "searchable_text": "The superseded published finding.",
                }],
            }),
            encoding="utf-8",
        )

        asyncio.run(store.write_index([]))

        payload = json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))
        assert payload["articles"][0]["searchable_text"] == "The updated published finding."

    def test_existing_search_text_is_removed_when_article_is_no_longer_published(self, tmp_path):
        from newsroom.pipeline.publish import ArticleStore

        article = self._published()
        published_payload = self._servable_payload(article)
        published_payload["status"] = "retracted"
        store = ArticleStore(local_dir=tmp_path, account_url="")
        asyncio.run(store.write_published(article.slug, published_payload))
        (tmp_path / "index.json").write_text(
            json.dumps({
                "generated_at": article.created_at,
                "count": 1,
                "articles": [{
                    "slug": article.slug,
                    "tier": "A",
                    "published_at": article.published_at,
                    "searchable_text": "Previously published article text.",
                }],
            }),
            encoding="utf-8",
        )

        asyncio.run(store.write_index([]))

        payload = json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))
        assert "searchable_text" not in payload["articles"][0]

    def test_existing_search_text_is_removed_when_article_fails_servable_guard(self, tmp_path):
        from newsroom.pipeline.publish import ArticleStore

        article = self._published()
        unpublished_verdict = self._servable_payload(article)
        unpublished_verdict["provenance"]["validator"]["checks"][0]["passed"] = False
        store = ArticleStore(local_dir=tmp_path, account_url="")
        asyncio.run(store.write_published(article.slug, unpublished_verdict))
        (tmp_path / "index.json").write_text(
            json.dumps({
                "generated_at": article.created_at,
                "count": 1,
                "articles": [{
                    "slug": article.slug,
                    "tier": "A",
                    "published_at": article.published_at,
                    "searchable_text": "Previously published article text.",
                }],
            }),
            encoding="utf-8",
        )

        asyncio.run(store.write_index([]))

        payload = json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))
        assert "searchable_text" not in payload["articles"][0]

    def test_existing_search_text_is_removed_when_published_article_is_missing(self, tmp_path):
        from newsroom.pipeline.publish import ArticleStore

        store = ArticleStore(local_dir=tmp_path, account_url="")
        (tmp_path / "index.json").write_text(
            json.dumps({
                "generated_at": "2026-08-24T00:00:00Z",
                "count": 1,
                "articles": [{
                    "slug": "orphaned-search-entry",
                    "tier": "A",
                    "published_at": "2026-08-24T00:00:00Z",
                    "searchable_text": "unverified indexed content",
                }],
            }),
            encoding="utf-8",
        )

        asyncio.run(store.write_index([]))

        payload = json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))
        assert "searchable_text" not in payload["articles"][0]

    @pytest.mark.parametrize(
        ("indexed", "kept"),
        [
            pytest.param(
                "Text verified by the last index write.",
                "Text verified by the last index write.",
                id="kept-as-is",
            ),
            pytest.param("y" * 5_000, "y" * 4_000, id="kept-within-the-cap"),
        ],
    )
    def test_a_failed_published_read_keeps_existing_search_text(
        self, tmp_path, monkeypatch, indexed, kept
    ):
        """A transient storage error is not evidence the article went away."""
        from newsroom.pipeline.publish import ArticleStore

        store = ArticleStore(local_dir=tmp_path, account_url="")
        (tmp_path / "index.json").write_text(
            json.dumps({
                "generated_at": "2026-08-24T00:00:00Z",
                "count": 1,
                "articles": [{
                    "slug": "estonia-s-unemployment-rate-at-6-6-in-june-2026-aae775",
                    "tier": "A",
                    "published_at": "2026-08-24T00:00:00Z",
                    "searchable_text": indexed,
                }],
            }),
            encoding="utf-8",
        )

        def unavailable(slug):
            raise OSError(f"transient storage failure reading {slug}")

        monkeypatch.setattr(store, "_read_published", unavailable)
        asyncio.run(store.write_index([]))

        payload = json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))
        assert payload["articles"][0]["searchable_text"] == kept

    @pytest.mark.parametrize("stored", ["null", "[]", "{not json"])
    def test_existing_search_text_is_removed_when_stored_article_is_invalid(
        self, tmp_path, stored
    ):
        """A document that was read but is not an article is not a transient failure."""
        from newsroom.pipeline.publish import ArticleStore

        slug = "estonia-s-unemployment-rate-at-6-6-in-june-2026-aae775"
        store = ArticleStore(local_dir=tmp_path, account_url="")
        (tmp_path / f"{slug}.json").write_text(stored, encoding="utf-8")
        (tmp_path / "index.json").write_text(
            json.dumps({
                "generated_at": "2026-08-24T00:00:00Z",
                "count": 1,
                "articles": [{
                    "slug": slug,
                    "tier": "A",
                    "published_at": "2026-08-24T00:00:00Z",
                    "searchable_text": "Text of an article that can no longer be read.",
                }],
            }),
            encoding="utf-8",
        )

        asyncio.run(store.write_index([]))

        payload = json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))
        assert "searchable_text" not in payload["articles"][0]

    def test_the_status_is_one_the_guards_recognise(self, tmp_path):
        """Both consumers use an allow list, so a status they have never heard
        of fails closed and the article silently disappears. Emitting one is a
        way to take the front page down without an error anywhere."""
        payload = self._index(tmp_path, [self._published()])

        assert payload["articles"][0]["status"] in SHOWABLE_STATUSES

    def test_a_withheld_entry_would_now_be_dropped(self, tmp_path):
        """Proves the pair composes: emit the field, and the guard bites.

        Built by hand rather than through ``write_index``, because
        ``is_servable`` correctly refuses to index a retracted article in the
        first place. This is the half-failure case -- the stale entry that
        survives when ``drop_from_index`` does not complete.
        """
        payload = self._index(tmp_path, [self._published()])
        entry = dict(payload["articles"][0])

        assert is_renderable_summary(entry)

        entry["status"] = "retracted"
        assert not is_renderable_summary(entry), (
            "a retracted entry left behind by a half-completed drop would still "
            "reach the front page"
        )

    def test_an_entry_without_a_status_is_still_shown(self, tmp_path):
        """Everything published before the field existed must not vanish."""
        payload = self._index(tmp_path, [self._published()])
        entry = dict(payload["articles"][0])
        entry.pop("status")

        assert is_renderable_summary(entry)

    def test_the_three_allow_lists_agree(self):
        """Python, TypeScript and JavaScript each hold this list separately.

        Two surfaces read this index and a third writes it; a rule that holds
        on one of them is not a rule.
        """
        root = pathlib.Path(__file__).resolve().parents[3]
        ts = (root / "src" / "news-api.ts").read_text(encoding="utf-8")
        js = (root / "api" / "shared" / "newsroom.js").read_text(encoding="utf-8")

        for name, source in (("news-api.ts", ts), ("newsroom.js", js)):
            for status in SHOWABLE_STATUSES:
                assert f"'{status}'" in source, f"{name} does not allow {status!r}"
            assert "'retracted'" not in source.split("STATUSES")[1].split("]")[0], (
                f"{name} allows a retracted article through"
            )
