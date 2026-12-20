"""Stage 6 — publish.

The store refuses to write a ``published`` article whose provenance does not
carry a passing verdict. That is a second, independent enforcement of the same
rule the renderer applies: even if a bug set the status, the bytes never reach
the container the site reads from.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path
from typing import Any, Callable, Sequence

from newsroom.pipeline import config
from newsroom.pipeline.ids import slug_problem
from newsroom.pipeline.models import Article, isoformat, utcnow
from newsroom.pipeline.safety import UnregisteredSourceError, registry
from newsroom.validator import is_servable as article_is_servable

log = logging.getLogger(__name__)
_local_update_lock = threading.Lock()

#: How long a reader's browser may reuse a copy without asking.
#:
#: Both were previously written with no content settings at all, so Azure
#: served them as `application/octet-stream` with no `Cache-Control`. Browsers
#: fall back to heuristic caching in that case, and a front page pinned to a
#: stale index is a serious defect for a news site specifically: the portal
#: kept showing articles and correspondent names that had since been replaced,
#: which read as "the site is broken" rather than "your cache is old".
#:
#: The index is the freshness-critical document — it is what the front page
#: reads — so it gets a short window and must revalidate. Individual articles
#: are effectively immutable once published (a correction changes the file, but
#: that is rare and the index links it), so they can be cached longer.
_INDEX_CACHE_CONTROL = "public, max-age=60, must-revalidate"
_ARTICLE_CACHE_CONTROL = "public, max-age=300"
_INDEX_SEARCHABLE_TEXT_MAX_CHARS = 4_000

#: Validator checks whose recorded pass is the provenance of reproduced tier B
#: text: it byte-matched the archived feed bytes, it carries the registered
#: attribution, and no prose of ours was mixed into it. Without them on record
#: nothing shows where a card's ``full_text`` came from.
_FULL_TEXT_PROVENANCE_CHECKS = (
    "snippet_verbatim",
    "attribution_present",
    "no_rewrite_of_restricted_source",
)


def _bounded_search_text(text: str) -> str:
    return " ".join(text.split())[:_INDEX_SEARCHABLE_TEXT_MAX_CHARS].rstrip()


def _licensed_full_text(article: Any) -> str | None:
    """Tier B ``full_text`` we are licensed to republish, or ``None``.

    Fails closed. The registry must still license the source for verbatim
    republication -- tier B, never rewritten, a declared licence, and not
    ``research_only``, which ``syndicate`` never republishes -- and the
    article's own provenance must show the text was copied verbatim from that
    source and passed the validator's reproduction checks.
    """
    syndicated = article.get("syndicated") if isinstance(article, dict) else article.syndicated
    if not isinstance(syndicated, dict):
        return None
    source_id = syndicated.get("source_id")
    full_text = syndicated.get("full_text")
    if not isinstance(source_id, str) or not source_id or not isinstance(full_text, str):
        return None
    try:
        source = registry().get(source_id)
    except UnregisteredSourceError:
        return None
    if (
        source.tier != "B"
        or source.rewrite_allowed
        or source.research_only
        or not source.licence.strip()
        or syndicated.get("attribution") != source.attribution
        or syndicated.get("snippet_is_verbatim") is not True
    ):
        return None

    provenance = article.get("provenance") if isinstance(article, dict) else article.provenance
    if not isinstance(provenance, dict):
        return None
    cited = provenance.get("sources")
    if not isinstance(cited, list) or not any(
        isinstance(entry, dict) and entry.get("source_id") == source_id for entry in cited
    ):
        return None
    verdict = provenance.get("validator")
    if not isinstance(verdict, dict) or verdict.get("passed") is not True:
        return None
    checks = verdict.get("checks")
    if not isinstance(checks, list):
        return None
    recorded = [
        check
        for check in checks
        if isinstance(check, dict) and check.get("name") in _FULL_TEXT_PROVENANCE_CHECKS
    ]
    if {check.get("name") for check in recorded} != set(_FULL_TEXT_PROVENANCE_CHECKS) or any(
        check.get("passed") is not True for check in recorded
    ):
        return None
    return full_text


def _searchable_text(article: Any) -> str | None:
    """Bounded article prose or registered, licensed tier B full text."""
    tier = article.get("tier") if isinstance(article, dict) else getattr(article, "tier", None)
    if tier == "A":
        body = article.get("body", []) if isinstance(article, dict) else article.body
        blocks = body if isinstance(body, list) else []
        fragments = []
        for block in blocks:
            block_type = (
                block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
            )
            if block_type != "paragraph":
                continue
            text = block.get("text") if isinstance(block, dict) else getattr(block, "text", None)
            if isinstance(text, str):
                fragments.append(text)
    elif tier == "B":
        full_text = _licensed_full_text(article)
        if full_text is None:
            return None
        fragments = [full_text]
    else:
        return None

    return _bounded_search_text(" ".join(fragments))


def _content_settings(cache_control: str) -> Any:
    """Built lazily: the Azure SDK is not a dependency of the local-only path."""
    from azure.storage.blob import ContentSettings

    return ContentSettings(
        content_type="application/json; charset=utf-8",
        cache_control=cache_control,
    )


class NotServable(RuntimeError):
    """Raised when something tries to publish an unvalidated article."""


#: Statuses that keep the reader-facing URL ``<slug>.json``.
#:
#: ``corrected`` and ``retracted`` belong here as much as ``published`` does.
#: The corrections policy promises that a retracted story's "page stays up,
#: showing why. We do not delete the evidence" — and a status-prefixed path
#: would 404 the very page a reader follows a correction notice to reach.
#: ``is_servable`` already keeps them out of the index and the feeds, which is
#: what "removed from feeds" means; the stable URL is how the record stays
#: public rather than merely archived.
_READER_FACING = frozenset({"published", "corrected", "retracted"})


def is_servable(article: Article) -> bool:
    verdict = (article.provenance or {}).get("validator") or {}
    return bool(verdict.get("passed")) and article.status == "published"


class ArticleStore:
    """Writes finished articles to a local directory and, when configured, Blob."""

    def __init__(
        self,
        *,
        local_dir: Path | None = None,
        account_url: str | None = None,
        container: str | None = None,
    ) -> None:
        self._local_dir = Path(local_dir or (config.LOCAL_ARCHIVE_DIR.parent / ".newsroom-articles"))
        self._account_url = account_url if account_url is not None else config.STORAGE_ACCOUNT_URL
        self._container = container or config.ARTICLES_CONTAINER
        self._blob: Any = None
        self._blob_failed = False

    def _container_client(self) -> Any:
        if self._blob_failed:
            raise RuntimeError("configured article storage is unavailable")
        if self._blob is not None or not self._account_url:
            return self._blob
        try:
            from azure.core.exceptions import ResourceExistsError
            from azure.identity import DefaultAzureCredential
            from azure.storage.blob import BlobServiceClient

            service = BlobServiceClient(self._account_url, credential=DefaultAzureCredential())
            container = service.get_container_client(self._container)
            try:
                container.create_container()
            except ResourceExistsError:
                pass
            self._blob = container
        except Exception as exc:  # noqa: BLE001
            self._blob_failed = True
            raise RuntimeError("configured article storage is unavailable") from exc
        return self._blob

    def _write_document(self, name: str, body: bytes, cache_control: str) -> None:
        container = self._container_client()
        if container is None:
            self._write_local(name, body)
            return
        container.upload_blob(
            name=name, data=body, overwrite=True,
            content_settings=_content_settings(cache_control),
        )
        try:
            self._write_local(name, body)
        except OSError:
            log.warning("local mirror failed after durable upload of %s", name, exc_info=True)

    def _read_authoritative(self, name: str) -> Any:
        container = self._container_client()
        if container is not None:
            from azure.core.exceptions import ResourceNotFoundError

            try:
                payload = json.loads(container.download_blob(name).readall())
            except ResourceNotFoundError as exc:
                # A missing document can be initialised; a missing container cannot.
                if exc.error_code == "BlobNotFound":
                    return None
                raise
        else:
            local = self._local_dir / name
            try:
                payload = json.loads(local.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return None
        if payload is None:
            raise ValueError(f"null publication document: {name}")
        return payload

    @staticmethod
    def blob_name_for(article: Article) -> str:
        """Where an article is stored.

        A PUBLISHED article lives at ``<slug>.json``, flat at the container
        root, because that is the address the reader asks for: ``news-api.ts``
        fetches ``${BASE}/${slug}.json`` and the route is ``/article/<slug>``.
        A dated path would give every story a URL that depends on when it was
        generated, and the frontend would 404 on all of them -- which is
        exactly what happened: the front page listed two articles and both
        links led to "Article not found", with the only clue a 404 in the
        console reading "The specified blob does not exist".

        A CORRECTED or RETRACTED article keeps that same address. The
        corrections policy promises that a retracted story's "page stays up,
        showing why. We do not delete the evidence" — and moving the blob to a
        status prefix would 404 the very page a reader follows a correction
        notice to reach. ``is_servable`` already keeps it out of the index and
        the feeds, which is what "removed from feeds" means; the URL is how
        the record stays public.

        Everything NOT published keeps a dated, status-prefixed path. Rejected
        drafts are an audit trail, never reachable content, and grouping them
        by day is how you review a bad afternoon.
        """
        if article.status in _READER_FACING:
            return f"{article.slug}.json"
        return f"{article.status}/{article.created_at[:10]}/{article.slug}.json"

    async def put(self, article: Article) -> str:
        if article.status == "published" and not is_servable(article):
            raise NotServable(
                f"{article.id} is marked published without a passing validator verdict"
            )
        # The schema has declared this pattern since the first commit and
        # nothing ever checked it, so the store is where the check goes: an
        # article whose own URL the frontend will refuse must not reach the
        # container at all.
        problem = slug_problem(article.slug)
        if problem is not None:
            raise NotServable(f"{article.id}: {problem}")
        name = self.blob_name_for(article)
        body = json.dumps(article.to_json(), ensure_ascii=False, indent=2).encode("utf-8")
        await asyncio.to_thread(self._write_document, name, body, _ARTICLE_CACHE_CONTROL)
        return name

    def _write_local(self, name: str, body: bytes) -> None:
        target = self._local_dir / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)

    def _read_json(self, name: str) -> dict[str, Any] | None:
        payload = self._read_authoritative(name)
        if payload is not None and not isinstance(payload, dict):
            raise ValueError(f"invalid object document: {name}")
        return payload

    async def read_json(self, name: str) -> dict[str, Any] | None:
        """A JSON document written by :meth:`put_json`, or ``None``.

        Only a missing document returns ``None``. Corrections, retractions and
        operational state share this reader: stale local fallback or corruption
        must not become permission to replace the authoritative document.
        """
        return await asyncio.to_thread(self._read_json, name)

    def _put_json(self, name: str, payload: dict[str, Any], cache_control: str) -> str:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self._write_document(name, body, cache_control)
        return name

    async def put_json(
        self, name: str, payload: dict[str, Any], *, cache_control: str = _INDEX_CACHE_CONTROL
    ) -> str:
        """Write an arbitrary JSON document to the articles container.

        Used for operational documents that are not articles — the run report —
        so they get the same dual local/blob write, the same managed-identity
        credential and the same failure handling as everything else, rather than
        a second copy of all three.
        """
        return await asyncio.to_thread(self._put_json, name, payload, cache_control)

    def _update_json(self, name: str, update: Callable[[Any], dict[str, Any]]) -> dict[str, Any]:
        container = self._container_client()
        if container is None:
            with _local_update_lock:
                try:
                    previous = self._read_authoritative(name)
                except ValueError:
                    previous = None
                document = update(previous)
                self._put_json(name, document, _INDEX_CACHE_CONTROL)
                return document

        from azure.core import MatchConditions
        from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError

        for _ in range(10):
            try:
                blob = container.download_blob(name)
                etag = blob.properties.etag
                try:
                    previous = json.loads(blob.readall())
                except ValueError:
                    previous = None
            except ResourceNotFoundError as exc:
                if exc.error_code != "BlobNotFound":
                    raise
                previous, etag = None, None
            document = update(previous)
            body = json.dumps(document, ensure_ascii=False, indent=2).encode("utf-8")
            options = {"overwrite": False} if etag is None else {
                "overwrite": True, "etag": etag, "match_condition": MatchConditions.IfNotModified,
            }
            try:
                container.upload_blob(name=name, data=body, content_settings=_content_settings(_INDEX_CACHE_CONTROL), **options)
            except (ResourceExistsError, ResourceModifiedError):
                continue
            try:
                self._write_local(name, body)
            except OSError:
                log.warning("local mirror failed after durable upload of %s", name, exc_info=True)
            return document
        raise RuntimeError(f"concurrent updates to {name} did not settle")

    async def update_json(
        self, name: str, update: Callable[[Any], dict[str, Any]]
    ) -> dict[str, Any]:
        """Atomically update an operational JSON document."""
        return await asyncio.to_thread(self._update_json, name, update)

    def _read_published(self, slug: str) -> dict[str, Any] | None:
        """The stored JSON for a published article, or ``None``.

        Returns the raw document rather than an :class:`Article`. A correction
        annotates a story that already exists, and round-tripping it through the
        dataclass would quietly drop anything the dataclass does not model —
        which for a file written by an older version of this pipeline is exactly
        the part worth preserving.
        """
        payload = self._read_authoritative(f"{slug}.json")
        if payload is not None and not isinstance(payload, dict):
            raise ValueError(f"invalid published article: {slug}")
        return payload

    def _write_published(self, slug: str, payload: dict[str, Any]) -> None:
        name = f"{slug}.json"
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self._write_document(name, body, _ARTICLE_CACHE_CONTROL)

    async def read_published(self, slug: str) -> dict[str, Any] | None:
        return await asyncio.to_thread(self._read_published, slug)

    async def write_published(self, slug: str, payload: dict[str, Any]) -> None:
        await asyncio.to_thread(self._write_published, slug, payload)

    CORRECTIONS_BLOB = "corrections.json"
    #: The front page. Named once because two modules now read it.
    INDEX_BLOB = "index.json"

    def _read_corrections_log(self) -> list[dict[str, Any]]:
        payload = self._read_authoritative(self.CORRECTIONS_BLOB)
        if payload is None:
            return []
        if not isinstance(payload, list) or any(not isinstance(e, dict) for e in payload):
            raise ValueError("invalid corrections log")
        return payload

    #: Reserved room for our own reporting, and a separate ceiling for link-outs.
    #:
    #: A SINGLE DATE-SORTED CAP DOES NOT WORK HERE, and the reason is arithmetic
    #: rather than editorial. Tier C is minted at feed velocity — LSM, ERR and
    #: EUobserver supplied 154 of the 161 entries in the live index — while tier A
    #: is written only when the data warrants it, which is nought to eight a day.
    #: Sorting the two together by date and keeping the newest N has exactly one
    #: outcome, and replaying the live index proved it: one further run's worth of
    #: syndication evicts all seven original articles and leaves an index that is
    #: 200/200 link-outs. The front page then reads "Nothing to report yet today"
    #: beside a full rail of other outlets' headlines.
    #:
    #: The articles survive in storage; only their index entries are lost. That
    #: is not a consolation. This file's own docstring says an article missing
    #: from the index "is invisible however faithfully it was stored".
    #:
    #: So the budgets are separate. Syndication cannot take our allocation at any
    #: ratio, however fast the feeds run. 150 originals is roughly a month of
    #: archive at the rate we actually publish; 50 link-outs is far more than the
    #: rail shows, which is four at a time.
    INDEX_MAX_OURS = 150
    INDEX_MAX_ELSEWHERE = 50
    INDEX_MAX_ENTRIES = INDEX_MAX_OURS + INDEX_MAX_ELSEWHERE

    @classmethod
    def _apply_budgets(cls, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Truncate each kind against its own ceiling, then restore date order.

        ``entries`` arrives newest-first, so taking a prefix of each group keeps
        the newest of that kind. Tier B counts as ours: it is a press release we
        chose to carry under licence, it is not produced at feed velocity, and
        grouping it with tier C would let the rail evict it.
        """
        ours = [e for e in entries if e.get("tier") != "C"][: cls.INDEX_MAX_OURS]
        elsewhere = [e for e in entries if e.get("tier") == "C"][: cls.INDEX_MAX_ELSEWHERE]
        kept = {id(e) for e in ours} | {id(e) for e in elsewhere}
        return [e for e in entries if id(e) in kept]

    def _append_corrections(self, entries: Sequence[dict[str, Any]]) -> int:
        """Add to the public log, append-only, and return the new total.

        A BARE JSON ARRAY, not an object with a ``corrections`` key. The reader
        is ``fetchCorrections`` in ``src/news-api.ts``, which does
        ``if (!Array.isArray(raw)) return []`` — so wrapping this the way
        ``index.json`` is wrapped would produce an empty log with no error
        anywhere, which is the failure this file already has a history of.

        Append-only is the policy, not an implementation detail: the corrections
        page is the one place a reader can audit us, and a log we can rewrite is
        not evidence of anything.
        """
        existing = self._read_corrections_log()
        seen = {
            (str(e.get("slug")), str(e.get("corrected_at")), str(e.get("description")))
            for e in existing
        }
        for entry in entries:
            key = (
                str(entry.get("slug")),
                str(entry.get("corrected_at")),
                str(entry.get("description")),
            )
            if key not in seen:
                existing.append(entry)
                seen.add(key)
        body = json.dumps(existing, ensure_ascii=False, indent=2).encode("utf-8")
        self._write_document(self.CORRECTIONS_BLOB, body, _INDEX_CACHE_CONTROL)
        return len(existing)

    async def append_corrections(self, entries: Sequence[dict[str, Any]]) -> int:
        return await asyncio.to_thread(self._append_corrections, entries)

    def _read_existing_index(self) -> list[dict[str, Any]]:
        """Entries already on the front page, from blob if available else local.

        Blob is authoritative: a local run must not be able to publish a front
        page built from one machine's leftovers.
        """
        payload = self._read_authoritative(self.INDEX_BLOB)
        if payload is None:
            return []
        existing = payload.get("articles") if isinstance(payload, dict) else None
        if not isinstance(existing, list) or any(not isinstance(e, dict) for e in existing):
            raise ValueError("invalid publication index")
        return existing

    @staticmethod
    def _dedupe_by_signal(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Keep one article per deterministic signal, the newest.

        A signal is a specific finding in a specific series for a specific
        period — "Estonian unemployment in June 2026 sits below its four-year
        seasonal average". Re-running the pipeline regenerates it, and because
        the slug is derived from the headline and the model rephrases the
        headline each time, every run minted what looked like a new story:

            Estonia's Unemployment Rate at 6.6% in June 2026
            Estonia's Unemployment Rate Declines in June 2026
            Estonia's Unemployment Rate Declines to 6.6% in June 2026

        Three slugs, three index entries, one fact. A front page that reports
        the same figure three times in different words is worse than one that
        reports it once, and it is the sort of thing a reader notices before
        anything else.

        Entries arrive newest-first, so the first sighting of a signal wins and
        later re-tellings are dropped. Entries without a signal id — tier B and
        C syndication, and anything published before this field existed — are
        never deduped, because there is nothing to compare and dropping them on
        a missing key would silently empty the syndication rail.
        """
        seen: set[str] = set()
        kept: list[dict[str, Any]] = []
        for entry in entries:
            signal_id = entry.get("signal_id")
            if isinstance(signal_id, str) and signal_id:
                if signal_id in seen:
                    continue
                seen.add(signal_id)
            kept.append(entry)
        return kept

    async def published_slugs(self) -> set[str]:
        """Slugs already on the front page.

        Used to skip re-deciding a syndicated card the wire has already run. A
        tier B/C slug is derived from the feed item's own guid, so it is the
        same on every run the item appears in the feed — which is every run for
        as long as the outlet keeps it there.
        """
        entries = await asyncio.to_thread(self._read_existing_index)
        return {
            entry["slug"]
            for entry in entries
            if isinstance(entry.get("slug"), str) and entry["slug"]
        }

    async def drop_from_index(self, slugs: Sequence[str]) -> int:
        """Remove entries from the front page. Returns how many remain.

        Needed because ``write_index`` MERGES the existing index with the
        current run's articles, keyed on slug — so an article that stops being
        servable does not leave the index by itself. A retracted story would
        stay on the front page and in the feed, and, worse, its
        ``signal_finding`` would go on suppressing the corrected version, so
        the newsroom would withdraw a wrong article and then refuse to replace
        it.
        """
        removing = {slug for slug in slugs if slug}
        if not removing:
            return 0
        entries = [
            entry
            for entry in await asyncio.to_thread(self._read_existing_index)
            if entry.get("slug") not in removing
        ]
        payload = {
            "generated_at": isoformat(utcnow()),
            "count": len(entries),
            "articles": entries,
        }
        await self.put_json(self.INDEX_BLOB, payload)
        log.warning("dropped %d article(s) from the index", len(removing))
        return len(entries)

    async def published_findings(self) -> set[str]:
        """Findings already on the front page, for ranking to suppress.

        Read from the index rather than kept in a separate ledger, because the
        index is already the durable, blob-authoritative record of what this
        wire has published and a second store would be a second thing to drift.

        Entries written before ``signal_finding`` existed carry none, and are
        simply absent from the result: an unknown history means nothing is
        suppressed, which fails towards publishing a duplicate rather than
        towards silently withholding a story.
        """
        entries = await asyncio.to_thread(self._read_existing_index)
        return {
            entry["signal_finding"]
            for entry in entries
            if isinstance(entry.get("signal_finding"), str) and entry["signal_finding"]
        }

    async def write_index(self, articles: Sequence[Article]) -> str:
        """A compact index of servable articles, for the frontend to fetch.

        The shape is fixed by ``ArticleSummary`` in ``src/news-types.ts`` and is
        enforced at render time by ``isRenderableSummary`` in ``src/news-api.ts``:
        a tier A entry must carry a ``persona`` OBJECT with a ``name``, and a
        tier B/C entry a ``syndicated`` object with ``attribution`` and
        ``original_url``. Entries that do not match are dropped silently by the
        reader, which is the right behaviour for the client and a miserable
        thing to debug from the server.

        THE INDEX ACCUMULATES. It is the front page of a news site, not a
        report on the last run. This previously rebuilt the index from only the
        current run's articles, so the first run that published nothing --
        which is the *designed* behaviour on a quiet day -- silently erased
        every story already on the front page. A wire that deletes its archive
        whenever the data is unremarkable is not a wire.

        Entries are keyed by slug so a re-run that regenerates the same story
        updates it rather than duplicating it. Our own reporting and other
        outlets' link-outs are then truncated against *separate* budgets, so the
        file cannot grow without bound and syndication cannot evict journalism.
        See ``INDEX_MAX_OURS``.
        """
        fresh = [
            {
                "id": a.id,
                "slug": a.slug,
                "tier": a.tier,
                "section": a.section,
                "headline": a.headline,
                "dek": a.dek,
                "persona": a.persona or None,
                "syndicated": (
                    {
                        "attribution": (a.syndicated or {}).get("attribution"),
                        "original_url": (a.syndicated or {}).get("original_url"),
                        "snippet": (a.syndicated or {}).get("snippet"),
                    }
                    if a.syndicated
                    else None
                ),
                "published_at": a.published_at or a.created_at,
                "countries": a.countries,
                # What kind of piece this is. The feed shows it beside the tier
                # badge, and the feed cannot see provenance — so this has to be
                # on the summary, not derived from `signal_detector` behind it.
                "format": a.format,
                # The article's own state, so a consumer of the index can honour
                # it without fetching the article.
                #
                # `is_servable` below means every entry written here is
                # `published`, so this looks redundant. It is not: `drop_from_index`
                # removes a retracted article, and if that ever half-fails — a
                # transient blob error between `write_published` and the index
                # rebuild — the stale entry is what remains, and RSS carries a
                # withdrawn headline to clients that never come back for the
                # correction. `ourArticles` in `api/shared/newsroom.js` guards
                # against exactly that, and the guard cannot fire on a field the
                # entry does not carry.
                "status": a.status,
                # The deterministic signal this story came from. Two articles
                # sharing one signal are two tellings of the same finding, not
                # two stories, and the index dedupes on it below.
                "signal_id": (a.provenance or {}).get("signal_id"),
                # The reading itself — metric, geography, period — which is what
                # ranking suppresses on next run. Broader than `signal_id` on
                # purpose: see `rank.finding_key`. Absent on entries written
                # before this field existed, and those are simply not
                # suppressed, which fails towards publishing rather than
                # towards silence.
                "signal_finding": (a.provenance or {}).get("signal_finding"),
                **(
                    {"searchable_text": searchable_text}
                    if (searchable_text := _searchable_text(a)) is not None
                    else {}
                ),
            }
            for a in articles
            if is_servable(a)
        ]

        by_slug: dict[str, dict[str, Any]] = {}
        for entry in await asyncio.to_thread(self._read_existing_index):
            slug = entry.get("slug")
            # Entries written before the slug was checked. They are still on
            # disk and still reachable by anyone holding the URL, but listing
            # them here advertises them in the feed and the sitemap, and the
            # frontend's own gate answers "Article not found".
            if isinstance(slug, str) and slug and slug_problem(slug) is None:
                by_slug[slug] = entry
        for entry in fresh:  # this run wins on a slug collision
            by_slug[entry["slug"]] = entry

        # Rebuild searchable text from the current published article on every
        # index write. Existing index text is untrusted: the article may have
        # changed, and an older or malformed value may exceed the current cap.
        # It is removed only when the article is verified missing, unpublished,
        # invalid or ineligible; a failed read keeps the bounded existing value.
        fresh_searchable_by_slug = {
            entry["slug"]: entry.get("searchable_text") for entry in fresh
        }
        for entry in by_slug.values():
            if entry.get("tier") == "C":
                entry.pop("searchable_text", None)
                continue
            if entry.get("tier") not in ("A", "B"):
                entry.pop("searchable_text", None)
                continue
            slug = entry.get("slug")
            if not isinstance(slug, str) or not slug:
                entry.pop("searchable_text", None)
                continue
            if slug in fresh_searchable_by_slug:
                searchable_text = fresh_searchable_by_slug[slug]
                if isinstance(searchable_text, str):
                    entry["searchable_text"] = searchable_text
                else:
                    entry.pop("searchable_text", None)
                continue
            try:
                article = await asyncio.to_thread(self._read_published, slug)
            except ValueError:
                # The document was read and is not an article (null, not an
                # object, or not JSON): verified unservable, so not searchable.
                log.warning("stored article %s is invalid; dropping its searchable text", slug)
                entry.pop("searchable_text", None)
                continue
            except Exception:
                # Unverified is not ineligible: a failed read must not erase
                # text an earlier write verified. Keep it, still bounded.
                log.warning(
                    "could not re-verify searchable text for %s; keeping the indexed value",
                    slug,
                    exc_info=True,
                )
                previous = entry.get("searchable_text")
                if isinstance(previous, str):
                    entry["searchable_text"] = _bounded_search_text(previous)
                else:
                    entry.pop("searchable_text", None)
                continue
            if (
                article is not None
                and article.get("tier") == entry.get("tier")
                and article.get("status") == "published"
                and article_is_servable(article)
            ):
                searchable_text = _searchable_text(article)
                if searchable_text is not None:
                    entry["searchable_text"] = searchable_text
                else:
                    entry.pop("searchable_text", None)
            else:
                entry.pop("searchable_text", None)

        entries = sorted(
            by_slug.values(), key=lambda e: str(e.get("published_at") or ""), reverse=True
        )
        entries = self._apply_budgets(self._dedupe_by_signal(entries))

        body = json.dumps(
            {"generated_at": isoformat(utcnow()), "count": len(entries), "articles": entries},
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        await asyncio.to_thread(self._write_document, self.INDEX_BLOB, body, _INDEX_CACHE_CONTROL)
        return self.INDEX_BLOB


__all__ = ["ArticleStore", "NotServable", "is_servable"]
