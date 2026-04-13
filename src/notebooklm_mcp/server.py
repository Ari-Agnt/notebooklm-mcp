"""
NotebookLM MCP server.

Wraps notebooklm-py (https://github.com/teng-lin/notebooklm-py) so that
Claude Desktop (and any other MCP client) can drive NotebookLM as a tool
surface via the Model Context Protocol.

Authentication is handled outside this server: run `notebooklm login` once
to store Google session cookies in ~/.notebooklm, then this server reads
them automatically via NotebookLMClient.from_storage().
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated

from fastmcp import FastMCP
from fastmcp import Context
from pydantic import Field

from notebooklm import NotebookLMClient, RPCError

mcp = FastMCP(
    name="notebooklm",
    instructions=(
        "Tools for interacting with Google NotebookLM. "
        "Requires a prior `notebooklm login` to store auth cookies. "
        "notebook_id values are returned by list/create calls and must be "
        "passed as-is to subsequent operations."
    ),
)


# ---------------------------------------------------------------------------
# Internal helper
# ---------------------------------------------------------------------------

async def _client() -> NotebookLMClient:
    """Return an authenticated client (reads cookies from ~/.notebooklm)."""
    return await NotebookLMClient.from_storage()


# ---------------------------------------------------------------------------
# Notebook management
# ---------------------------------------------------------------------------

@mcp.tool(
    description=(
        "List all NotebookLM notebooks in the authenticated account. "
        "Returns a list of objects with 'id' and 'title' fields. "
        "Use the 'id' value as notebook_id in subsequent tool calls."
    ),
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
async def notebooklm_list_notebooks() -> list[dict]:
    async with await _client() as c:
        notebooks = await c.notebooks.list()
    return [{"id": nb.id, "title": nb.title} for nb in notebooks]


@mcp.tool(
    description=(
        "Create a new empty NotebookLM notebook with the given title. "
        "Returns the new notebook's 'id' and 'title'. "
        "Use the returned 'id' to add sources or ask questions."
    ),
    annotations={"destructiveHint": False, "idempotentHint": False},
)
async def notebooklm_create_notebook(
    title: Annotated[str, Field(description="Display name for the new notebook (e.g. 'Q1 Research')")],
) -> dict:
    async with await _client() as c:
        nb = await c.notebooks.create(title)
    return {"id": nb.id, "title": nb.title}


# ---------------------------------------------------------------------------
# Source management
# ---------------------------------------------------------------------------

@mcp.tool(
    description=(
        "Add a source to a NotebookLM notebook. "
        "Supports web URLs (https://…), YouTube URLs (https://youtube.com/…), "
        "or pasted text (pass text_content instead of url). "
        "Set wait=true to block until NotebookLM finishes indexing the source "
        "before returning — recommended for sequential workflows. "
        "Returns the new source's 'id', 'title', and 'kind' (web_page, youtube, pasted_text, etc.)."
    ),
    annotations={"destructiveHint": False, "openWorldHint": True},
)
async def notebooklm_add_source(
    notebook_id: Annotated[str, Field(description="ID of the target notebook")],
    url: Annotated[
        str | None,
        Field(description="URL to add (web page or YouTube link). Omit if using text_content."),
    ] = None,
    text_content: Annotated[
        str | None,
        Field(description="Raw text to paste as a source. Omit if using url."),
    ] = None,
    text_title: Annotated[
        str | None,
        Field(description="Title for the pasted-text source (required when text_content is set)"),
    ] = None,
    wait: Annotated[
        bool,
        Field(description="Wait for source indexing to complete before returning (default: true)"),
    ] = True,
) -> dict:
    if url is None and text_content is None:
        raise ValueError("Provide either 'url' or 'text_content'.")
    if text_content is not None and url is not None:
        raise ValueError("Provide only one of 'url' or 'text_content', not both.")
    if text_content is not None and not text_title:
        raise ValueError("'text_title' is required when adding text content.")

    async with await _client() as c:
        if url is not None:
            source = await c.sources.add_url(notebook_id, url, wait=wait)
        else:
            source = await c.sources.add_text(notebook_id, text_title, text_content)

    return {"id": source.id, "title": source.title, "kind": str(source.kind)}


# ---------------------------------------------------------------------------
# Chat / Q&A
# ---------------------------------------------------------------------------

@mcp.tool(
    description=(
        "Ask a question against a NotebookLM notebook's sources. "
        "NotebookLM answers using only the notebook's indexed sources — "
        "it will not fabricate information outside those sources. "
        "Optionally restrict to specific source IDs (from notebooklm_list_sources). "
        "Returns the answer text and a list of citations (source_id + citation_number)."
    ),
    annotations={"readOnlyHint": True, "openWorldHint": False},
)
async def notebooklm_ask(
    notebook_id: Annotated[str, Field(description="ID of the notebook to query")],
    question: Annotated[str, Field(description="The question to ask the notebook")],
    source_ids: Annotated[
        list[str] | None,
        Field(description="Restrict answers to these source IDs only. Omit to use all sources."),
    ] = None,
) -> dict:
    async with await _client() as c:
        result = await c.chat.ask(notebook_id, question, source_ids=source_ids)

    citations = [
        {"citation_number": ref.citation_number, "source_id": ref.source_id}
        for ref in result.references
    ]
    return {"answer": result.answer, "citations": citations}


# ---------------------------------------------------------------------------
# Audio Overview generation
# ---------------------------------------------------------------------------

@mcp.tool(
    description=(
        "Generate an Audio Overview (podcast-style deep dive) for a notebook. "
        "The default format is a two-host conversational deep dive. "
        "Set wait=true (default) to block until generation completes and return "
        "the artifact_id ready for download via notebooklm_download_artifact. "
        "Set wait=false to return immediately with a task_id you can ignore "
        "(audio will be available later)."
    ),
    annotations={"destructiveHint": False, "idempotentHint": False},
)
async def notebooklm_generate_audio_overview(
    notebook_id: Annotated[str, Field(description="ID of the notebook")],
    instructions: Annotated[
        str | None,
        Field(description="Optional style instructions, e.g. 'make it engaging and use analogies'"),
    ] = None,
    wait: Annotated[
        bool,
        Field(description="Block until generation completes (default: true)"),
    ] = True,
) -> dict:
    async with await _client() as c:
        kwargs: dict = {}
        if instructions:
            kwargs["instructions"] = instructions
        status = await c.artifacts.generate_audio(notebook_id, **kwargs)

        if wait:
            status = await c.artifacts.wait_for_completion(notebook_id, status.task_id)
            artifacts = await c.artifacts.list_audio(notebook_id)
            artifact_id = artifacts[0].id if artifacts else None
            return {
                "status": "completed",
                "artifact_id": artifact_id,
                "message": "Audio overview ready. Use notebooklm_download_artifact to download.",
            }

    return {"status": "generating", "task_id": status.task_id}


# ---------------------------------------------------------------------------
# Artifact listing & download
# ---------------------------------------------------------------------------

@mcp.tool(
    description=(
        "List all generated artifacts (audio, video, report, quiz, flashcards, "
        "infographic, slide_deck, data_table, mind_map) in a notebook. "
        "Returns each artifact's 'id', 'title', and 'kind'. "
        "Use 'id' as artifact_id in notebooklm_download_artifact."
    ),
    annotations={"readOnlyHint": True},
)
async def notebooklm_list_artifacts(
    notebook_id: Annotated[str, Field(description="ID of the notebook")],
) -> list[dict]:
    async with await _client() as c:
        artifacts = await c.artifacts.list(notebook_id)
    return [{"id": a.id, "title": a.title, "kind": str(a.kind)} for a in artifacts]


_DOWNLOAD_DISPATCH = {
    "audio":      "download_audio",
    "video":      "download_video",
    "report":     "download_report",
    "quiz":       "download_quiz",
    "flashcards": "download_flashcards",
    "infographic":"download_infographic",
    "slide_deck": "download_slide_deck",
    "data_table": "download_data_table",
    "mind_map":   "download_mind_map",
}

@mcp.tool(
    description=(
        "Download a generated artifact to a local file. "
        "artifact_type must be one of: audio, video, report, quiz, flashcards, "
        "infographic, slide_deck, data_table, mind_map. "
        "dest_path is the full local path to write to (e.g. C:/Users/You/podcast.mp3). "
        "artifact_id is optional — omit to download the most recent artifact of that type. "
        "Output formats by type: audio→MP3/MP4, video→MP4, report→Markdown, "
        "quiz→JSON, flashcards→JSON, infographic→PNG, slide_deck→PDF, "
        "data_table→CSV, mind_map→JSON. "
        "Returns the path where the file was saved."
    ),
    annotations={"destructiveHint": False},
)
async def notebooklm_download_artifact(
    notebook_id: Annotated[str, Field(description="ID of the notebook")],
    artifact_type: Annotated[
        str,
        Field(
            description=(
                "Type of artifact to download. One of: "
                "audio, video, report, quiz, flashcards, "
                "infographic, slide_deck, data_table, mind_map"
            )
        ),
    ],
    dest_path: Annotated[
        str,
        Field(description="Absolute local path to write the file to, including filename and extension"),
    ],
    artifact_id: Annotated[
        str | None,
        Field(description="Specific artifact ID to download. Omit for the most recent of that type."),
    ] = None,
) -> dict:
    artifact_type = artifact_type.lower()
    if artifact_type not in _DOWNLOAD_DISPATCH:
        raise ValueError(
            f"Unknown artifact_type '{artifact_type}'. "
            f"Valid types: {', '.join(sorted(_DOWNLOAD_DISPATCH))}"
        )

    method_name = _DOWNLOAD_DISPATCH[artifact_type]

    # Ensure parent directory exists
    Path(dest_path).parent.mkdir(parents=True, exist_ok=True)

    async with await _client() as c:
        method = getattr(c.artifacts, method_name)
        kwargs: dict = {}
        if artifact_id:
            kwargs["artifact_id"] = artifact_id
        saved_path = await method(notebook_id, dest_path, **kwargs)

    return {"saved_to": str(saved_path)}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    """Run the MCP server over stdio (for Claude Desktop / MCP clients)."""
    mcp.run()


if __name__ == "__main__":
    main()
