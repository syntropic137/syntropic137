# Ubiquitous Language: artifacts

## Purpose

The vocabulary of the `artifacts` bounded context. These words have exactly
these meanings in code, in the API, in the CLI and in conversation. Where a term
here disagrees with any other document, this one is canonical.

For event-sourcing patterns - Event, Aggregate, Projection - see
`es-glossary.md`. A term belongs here when it names something this context's
users talk about, and there when it names a mechanism the platform provides.

Every bounded context has one of these, named
`<bounded-context>-ubiquitous-language.md`. See AGENTS.md, "Ubiquitous Language".

---

## Artifact

Something a Phase produced and the platform kept, identified by a UUID and
owned by the Execution that produced it. Created by `ArtifactCreated`, its
bytes stored separately and recorded by `ArtifactUploaded`.

An Artifact is a DIRECTORY of files, not a single file. That is the unit
mistake worth avoiding: a count of Artifacts is not a count of files, and the
two cannot be compared. See `orchestration`'s Inherited Phase, which carries
artifact ids and resolves them to files.

## Phase Output File

One file inside an Artifact, carrying its content and the workspace-relative
path it occupied (`source_path`). The path is optional only because Artifacts
created before `ArtifactCreated` v5 do not have one; a missing path means
"flat name only", never "guess a path".

Carries no artifact id of its own, which is why a caller cannot tell from the
files alone which of several requested Artifacts resolved - see issue #1460.
The query asked for them can, and refuses a request any of whose ids is Not
Readable Yet (#2417).

## Binary Content

An Artifact whose `content_type` is a binary type (`image/png`,
`application/pdf`, `application/octet-stream`, ...): content that is not valid
UTF-8 text, decided from its bytes and only then from its file extension. Its
bytes live in object storage and nowhere else - `ArtifactCreated` (v7) records
an empty `content`, and `content_hash`/`size_bytes` of the bytes. A binary
Artifact has no text form, so it is never a Primary Deliverable's text and is
read through `GET /artifacts/{id}/raw`. Before issue #990 there was no such
thing: every file was decoded as text, and a screenshot was stored as U+FFFD.

## Inline Text

Text content small enough to be embedded in the `ArtifactCreated` event:
at most `MAX_INLINE_TEXT_BYTES` (512 KiB) of UTF-8. Larger text is still text,
and is still a Primary Deliverable candidate, but it is stored the way Binary
Content is: an empty `content` in the event (v8) and the text at `storage_uri`
only. The bound exists because one append to the event store is capped at
4 MiB once serialized, and JSON escaping can make one byte six (issue #2042).
A large text Artifact with no `storage_uri` is refused rather than written.

## Primary Deliverable

The one Artifact of a Phase that represents its result, flagged
`is_primary_deliverable`. Distinguishes the thing a downstream Phase is meant
to read from the incidental files beside it.

## Latest Output

A Workflow Phase's newest Primary Deliverable across every Execution of that
Workflow: what the Phase last produced. Asked of the Workflow, not of one
Execution, which is why it is not the same query as Ownership by Execution.
An Artifact with no creation time is never the Latest Output, because nothing
says it is newer than anything. "Newest" is the latest instant, never the
latest timestamp text, and equal instants go to the lowest Artifact id.
`ArtifactListProjection.latest_deliverables`, one store read for every Phase;
served on `GET /workflows/{id}/latest-outputs`.

## Ownership by Execution

An Artifact is filed under the Execution that produced it, and the query that
retrieves it filters on that execution id. A resumed Execution inherits
Artifacts it did not produce, so the inheriting side must ask the Execution
that actually produced each one rather than its own id - the defect behind
#1462.

## Read by Id

Finding one Artifact by its full id (`GetArtifactHandler`, #1570). The
`artifact_summaries` read model answers first; when it has no row, the
Artifact aggregate does, because a read model that has not caught up is not
evidence that the Artifact is missing. The aggregate's `storage_uri` is what
locates the bytes, since the object key includes the workflow and execution
ids and the artifact id alone does not find it (#1652). A deleted Artifact is
not found either way. Listing and search are not reads by id and stay on the
read model.

## Not Readable Yet

An artifact id a Phase's collection (or a resume's inheritance) named that the
read model has no row for. The read model lags, so this is not evidence the
Artifact is missing, and it is never resolved by handing forward the rows that
ARE there: dropping the head would make the next file the Phase's alias, a
wrong deliverable. The injection query re-reads within a bound and then raises
`CollectedArtifactsNotReadableError` naming each Phase and id, which fails the
provision (#2417). A row that IS read but has no content is not this: it was
never a deliverable.

## Creation Time Recovery

`ArtifactCreationTimeRecovered` exists because some Artifacts were stored
without a trustworthy creation timestamp and it was reconstructed afterwards.

**Unclear:** whether recovery is still reachable for new Artifacts or is purely
historical. The event is present and the code path is not obviously dead;
someone who knows should either document the trigger here or delete the event.
