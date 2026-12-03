"""WikiJS MCP Server."""

import argparse
import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from .auth import AuthorizationError, WikiJSCredentialResolver
from .client import WikiJSClient
from .config import WikiJSConfig

logger = logging.getLogger(__name__)

Transport = Literal["stdio", "streamable-http"]
VALID_TRANSPORTS = ("stdio", "streamable-http")
READ_ONLY_ERROR = (
    "Wiki.js read-only mode is enabled. Mutation tools are disabled by "
    "WIKIJS_READ_ONLY=true."
)
Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


class CloudflareAccessMiddleware:
    """Validate Cloudflare Access before Streamable HTTP reaches MCP."""

    def __init__(self, app: ASGIApp, credential_resolver: WikiJSCredentialResolver):
        self.app = app
        self.credential_resolver = credential_resolver

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        assertion = self._header(scope, "cf-access-jwt-assertion")
        try:
            api_key = self.credential_resolver.resolve_for_assertion(assertion)
            scope["wikijs_api_key"] = api_key
        except AuthorizationError as exc:
            await self._reject(send, str(exc))
            return

        await self.app(scope, receive, send)

    @staticmethod
    def _header(scope: Scope, name: str) -> str | None:
        target = name.lower().encode("latin-1")
        for key, value in scope.get("headers", []):
            if key.lower() == target:
                return value.decode("latin-1")
        return None

    @staticmethod
    async def _reject(send: Send, message: str) -> None:
        body = json.dumps({"error": message}).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the command-line parser for the wikijs-mcp command."""
    parser = argparse.ArgumentParser(
        prog="wikijs-mcp",
        description="Wiki.js MCP server with stdio and Streamable HTTP transports.",
    )
    parser.add_argument(
        "--transport",
        choices=VALID_TRANSPORTS,
        default="stdio",
        help="MCP transport to use. Defaults to stdio.",
    )
    return parser


class WikiJSMCPServer:
    """MCP Server for Wiki.js integration."""

    def __init__(self):
        self.config = WikiJSConfig.load_config()
        self.app = FastMCP(
            name="wikijs-mcp-server",
            host=self.config.mcp_host,
            port=self.config.mcp_port,
            streamable_http_path=self.config.mcp_path,
            stateless_http=True,
            json_response=True,
            transport_security=TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=self.config.mcp_allowed_hosts,
                allowed_origins=self.config.mcp_allowed_origins,
            ),
            instructions=(
                "Wiki.js MCP server — workflow guidance:\n"
                "- Start by calling wiki_list_pages or wiki_get_tree to orient yourself.\n"
                "- wiki_list_pages returns a flat list with metadata, tags, and content type "
                "(good for filtering by tags or finding recent pages).\n"
                "- wiki_get_tree returns hierarchical folder structure "
                "(good for understanding page organization).\n"
                "- To read a page, use wiki_get_page with its path (human-friendly) or numeric ID "
                "(from list/search results).\n"
                "- Pages are identified by path for reading and by numeric ID for mutations "
                "(update, delete, move).\n"
                "- wiki_update_page supports surgical find-and-replace edits via the 'edits' "
                "parameter — prefer this over full content replacement for small changes.\n"
                "- Use metadata_only=True on wiki_get_page to fetch page info without content, "
                "saving context tokens during exploration.\n"
                "- Use wiki_list_tags to discover available tags, then filter wiki_list_pages by tag.\n"
                "- When creating a page without an explicit locale, the locale is resolved in this\n"
                "  order: WIKIJS_DEFAULT_LOCALE, the site's primary locale, then 'en'.\n"
                "- Use the asset tools (wiki_upload_asset, wiki_list_assets, wiki_create_asset_folder,\n"
                "  wiki_rename_asset, wiki_delete_asset) to manage files. Uploads require the\n"
                "  write:assets permission; folders are created on demand and wiki slugs are lowercased.\n"
            ),
        )
        self.credential_resolver = WikiJSCredentialResolver(self.config)
        self._setup_tools()

    def _ensure_writable(self) -> None:
        """Reject mutation tools when read-only mode is enabled."""
        if self.config.read_only:
            raise ToolError(READ_ONLY_ERROR)

    def _request_config(self) -> WikiJSConfig:
        """Return a config with the API key resolved for the current request."""
        if not self.config.multi_user_auth_enabled:
            return self.config

        try:
            request = self.app.get_context().request_context.request
        except ValueError as exc:
            raise ToolError(
                "Request context unavailable while multi-user authentication is enabled."
            ) from exc

        if request is None:
            raise ToolError(
                "Request context unavailable while multi-user authentication is enabled."
            )

        return self._request_config_for_request(request)

    def _request_config_for_request(self, request) -> WikiJSConfig:
        """Return a config copy with request-specific Wiki.js credentials."""
        api_key = getattr(request, "scope", {}).get("wikijs_api_key")
        if api_key:
            return self.config.model_copy(update={"api_key": api_key})

        assertion = request.headers.get("cf-access-jwt-assertion")
        try:
            api_key = self.credential_resolver.resolve_for_assertion(assertion)
        except AuthorizationError as exc:
            raise ToolError(str(exc)) from exc
        return self.config.model_copy(update={"api_key": api_key})

    def _wiki_client(self) -> WikiJSClient:
        """Create a request-scoped Wiki.js client."""
        return WikiJSClient(self._request_config())

    def _setup_tools(self):
        """Setup MCP tools."""

        @self.app.tool(
            description="Full-text search across all wiki pages. Returns matching page titles, paths, and descriptions. Use this when you know keywords but not the page location. When locale is omitted, the resolved default locale (WIKIJS_DEFAULT_LOCALE, then the site's primary locale, then 'en') is used."
        )
        async def wiki_search(
            query: str, limit: int = 10, locale: str | None = None
        ) -> str:
            """Search for pages in Wiki.js.

            Args:
                query: Search query for finding pages
                limit: Maximum number of results (default: 10)
                locale: Page locale to search in. Uses the wiki's resolved
                    default locale when omitted.
            """
            async with self._wiki_client() as client:
                results = await client.search_pages(query, limit, locale)

                if not results:
                    return f"No pages found for query: {query}"

                response = f"Found {len(results)} pages for query '{query}':\n\n"
                for page in results:
                    response += f"**{page['title']}**\n"
                    response += f"Path: {page['path']}\n"
                    if page.get("description"):
                        response += f"Description: {page['description']}\n"
                    if page.get("locale"):
                        response += f"Locale: {page['locale']}\n"
                    if page.get("id"):
                        response += f"ID: {page['id']}\n"
                    response += "\n"

                return response

        @self.app.tool(
            description="Retrieve a single wiki page by its path or numeric ID. Returns full content plus metadata (title, tags, editor, content type, dates). Use path for human-readable lookups, ID for follow-ups from list/search results. Set metadata_only=True to skip content and save context tokens."
        )
        async def wiki_get_page(
            path: str | None = None,
            id: int | None = None,
            locale: str | None = None,
            metadata_only: bool = False,
            include_render: bool = False,
        ) -> str:
            """Get a specific wiki page by path or ID.

            Args:
                path: Page path (e.g., 'docs/getting-started'). Use either path OR id, not both.
                id: Page ID. Use either path OR id, not both.
                locale: Page locale (only used with path). Uses the wiki's
                    resolved default locale when omitted (WIKIJS_DEFAULT_LOCALE,
                    then the site's primary locale, then 'en').
                metadata_only: If True, skip page content to save context tokens (default: False).
                include_render: If True, include rendered HTML output (default: False).
            """
            # Validate that exactly one of path or id is provided
            has_path = path is not None
            has_id = id is not None

            if not has_path and not has_id:
                raise ValueError("Either 'path' or 'id' parameter is required")
            if has_path and has_id:
                raise ValueError(
                    "Cannot specify both 'path' and 'id' parameters - use only one"
                )

            async with self._wiki_client() as client:
                if has_path:
                    page = await client.get_page_by_path(
                        path,
                        locale,
                        metadata_only=metadata_only,
                        include_render=include_render,
                    )
                else:
                    page = await client.get_page_by_id(
                        id, metadata_only=metadata_only, include_render=include_render
                    )

                if not page:
                    return "Page not found"

                response = f"# {page['title']}\n\n"
                response += f"**Path:** {page['path']}\n"
                response += f"**ID:** {page['id']}\n"
                if page.get("description"):
                    response += f"**Description:** {page['description']}\n"
                response += f"**Editor:** {page.get('editor', 'unknown')}\n"
                if page.get("contentType"):
                    response += f"**Content Type:** {page['contentType']}\n"
                response += f"**Locale:** {page.get('locale', 'en')}\n"
                if page.get("authorName"):
                    response += f"**Author:** {page['authorName']}\n"
                response += f"**Created:** {page['createdAt']}\n"
                response += f"**Updated:** {page['updatedAt']}\n"
                if page.get("tags"):
                    tags = [
                        tag.get("tag", tag.get("title", str(tag)))
                        for tag in page["tags"]
                    ]
                    response += f"**Tags:** {', '.join(tags)}\n"
                if not metadata_only:
                    response += "\n---\n\n"
                    response += page.get("content", "")

                if page.get("render"):
                    response += "\n\n---\n**Rendered HTML:**\n\n"
                    response += page["render"]

                return response

        @self.app.tool(
            description="List wiki pages with optional tag filtering, sort order and locale filter. Returns page metadata (including tags and content type) without content. Use this to discover what pages exist. Supports filtering by tags (AND logic) and ordering by CREATED, ID, PATH, TITLE, or UPDATED. When locale is omitted, pages from all locales are listed."
        )
        async def wiki_list_pages(
            limit: int = 50,
            tags: list[str] | None = None,
            order_by: str = "TITLE",
            order_by_direction: str = "ASC",
            locale: str | None = None,
        ) -> str:
            """List wiki pages with optional filtering and ordering.

            Args:
                limit: Number of pages to return (default: 50)
                tags: Filter by tags — only pages with ALL specified tags are returned (optional)
                order_by: Sort field — CREATED, ID, PATH, TITLE, or UPDATED (default: TITLE)
                order_by_direction: Sort direction — ASC or DESC (default: ASC)
                locale: Only list pages in this locale (optional). When omitted,
                    all locales are listed.
            """
            valid_order_by = {"CREATED", "ID", "PATH", "TITLE", "UPDATED"}
            if order_by not in valid_order_by:
                raise ValueError(
                    f"Invalid order_by value '{order_by}'. Must be one of: {', '.join(sorted(valid_order_by))}"
                )
            valid_directions = {"ASC", "DESC"}
            if order_by_direction not in valid_directions:
                raise ValueError(
                    f"Invalid order_by_direction value '{order_by_direction}'. Must be one of: {', '.join(sorted(valid_directions))}"
                )

            async with self._wiki_client() as client:
                pages = await client.list_pages(
                    limit,
                    tags=tags,
                    order_by=order_by,
                    order_by_direction=order_by_direction,
                    locale=locale,
                )

                if not pages:
                    return "No pages found"

                response = f"Found {len(pages)} pages (limit: {limit}):\n\n"
                if locale is not None:
                    response += f"Filtered by locale: {locale}\n\n"
                for page in pages:
                    response += f"**{page['title']}**\n"
                    response += f"Path: {page['path']} (ID: {page['id']})\n"
                    if page.get("description"):
                        response += f"Description: {page['description']}\n"
                    if page.get("contentType"):
                        response += f"Content Type: {page['contentType']}\n"
                    if page.get("tags"):
                        response += f"Tags: {', '.join(page['tags'])}\n"
                    response += f"Updated: {page['updatedAt']}\n\n"

                return response

        @self.app.tool(
            description="Get the hierarchical folder/page tree structure starting from a given path. Use this instead of list_pages when you need to understand how pages are organized in folders. Returns depth-indented entries showing folders and pages."
        )
        async def wiki_get_tree(
            parent_path: str = "",
            mode: str = "ALL",
            locale: str | None = None,
            parent_id: int | None = None,
        ) -> str:
            """Get wiki page tree structure.

            Args:
                parent_path: Parent path to get tree from (default: root)
                mode: Tree mode - ALL, FOLDERS, or PAGES (default: ALL)
                locale: Page locale. Uses the wiki's resolved default locale when
                    omitted (WIKIJS_DEFAULT_LOCALE, then the site's primary locale,
                    then 'en').
                parent_id: Parent tree item ID (optional, takes precedence over
                    parent_path)
            """
            async with self._wiki_client() as client:
                tree = await client.get_page_tree(parent_path, mode, locale, parent_id)

                if not tree:
                    return "No pages found in tree"

                response = (
                    f"Wiki page tree from '{parent_path or 'root'}' (mode: {mode}):\n\n"
                )
                for item in tree:
                    indent = "  " * item.get("depth", 0)
                    if item.get("isFolder"):
                        response += f"{indent}📁 {item['title']}/\n"
                    else:
                        response += f"{indent}📄 {item['title']} ({item['path']})\n"

                return response

        @self.app.tool(
            description="Create a new wiki page at the specified path. Content should match the wiki's editor format (usually markdown). When locale is omitted, it is resolved in this order: WIKIJS_DEFAULT_LOCALE, the site's primary locale, then 'en' — English is only the last-resort fallback. The page path determines its location in the wiki hierarchy (e.g., 'team/onboarding' creates under 'team')."
        )
        async def wiki_create_page(
            path: str,
            title: str,
            content: str,
            description: str = "",
            tags: list[str] = None,
            editor: str = "markdown",
            locale: str | None = None,
        ) -> str:
            """Create a new wiki page.

            Args:
                path: Page path (e.g., 'docs/new-feature')
                title: Page title
                content: Page content matching the selected editor format
                description: Page description (optional)
                tags: Page tags (optional)
                editor: Page editor format (default: 'markdown')
                locale: Page locale. Resolved as WIKIJS_DEFAULT_LOCALE, then the
                    site's primary locale, then 'en' when omitted.
            """
            self._ensure_writable()

            if tags is None:
                tags = []

            async with self._wiki_client() as client:
                result = await client.create_page(
                    path=path,
                    title=title,
                    content=content,
                    description=description,
                    tags=tags,
                    editor=editor,
                    locale=locale,
                )

                page_info = result.get("page", {})
                response = "✅ Successfully created page:\n\n"
                response += f"**Title:** {page_info.get('title', title)}\n"
                response += f"**Path:** {page_info.get('path', path)}\n"
                response += f"**ID:** {page_info.get('id', 'Unknown')}\n"

                return response

        @self.app.tool(
            description="Update an existing wiki page by its numeric ID. Supports two content-editing modes: (1) full replacement via 'content', or (2) surgical find-and-replace via 'edits' — a list of {old_text, new_text} pairs applied sequentially. Prefer 'edits' for small, targeted changes to avoid rewriting the entire page. Title, description, and tags can also be updated independently."
        )
        async def wiki_update_page(
            id: int,
            content: str | None = None,
            edits: list[dict] | None = None,
            title: str | None = None,
            description: str | None = None,
            tags: list[str] | None = None,
            locale: str | None = None,
        ) -> str:
            """Update an existing wiki page.

            Supports two modes for changing content:
            - Full replace: provide 'content' with the entire new page body.
            - Find-and-replace: provide 'edits' as a list of
              {"old_text": "...", "new_text": "..."} pairs. Each old_text is
              replaced with new_text in the existing page content.

            Use 'edits' for small changes to avoid regenerating the full page.
            Do not provide both 'content' and 'edits'.

            Args:
                id: Page ID to update
                content: Full replacement content in markdown (optional)
                edits: List of find-and-replace edits (optional)
                title: New page title (optional)
                description: New page description (optional)
                tags: New page tags (optional)
                locale: Target locale for the page. When omitted, the page's
                    current locale is preserved.
            """
            self._ensure_writable()

            if content is not None and edits is not None:
                raise ValueError(
                    "Cannot specify both 'content' and 'edits' — use one or the other"
                )

            applied_edits = []

            if edits is not None:
                async with self._wiki_client() as client:
                    current_page = await client.get_page_by_id(id)
                    if not current_page:
                        return f"Page with ID {id} not found"

                    current_content = current_page.get("content", "")

                    for edit in edits:
                        old_text = edit.get("old_text", "")
                        new_text = edit.get("new_text", "")

                        if not old_text:
                            raise ValueError(
                                "Each edit must have a non-empty 'old_text'"
                            )

                        if old_text not in current_content:
                            raise ValueError(
                                f"old_text not found in page content: {old_text[:80]!r}"
                            )

                        current_content = current_content.replace(old_text, new_text, 1)
                        applied_edits.append((old_text, new_text))

                    content = current_content

            async with self._wiki_client() as client:
                result = await client.update_page(
                    page_id=id,
                    content=content,
                    title=title,
                    description=description,
                    tags=tags,
                    locale=locale,
                )

                page_info = result.get("page", {})
                response = "Successfully updated page:\n\n"
                response += f"**Title:** {page_info.get('title', 'Unknown')}\n"
                response += f"**Path:** {page_info.get('path', 'Unknown')}\n"
                response += f"**ID:** {page_info.get('id', id)}\n"
                response += f"**Updated:** {page_info.get('updatedAt', 'Just now')}\n"

                if applied_edits:
                    response += f"\nApplied {len(applied_edits)} edit(s):\n"
                    for old_text, new_text in applied_edits:
                        old_preview = (
                            old_text[:60] + "..." if len(old_text) > 60 else old_text
                        )
                        new_preview = (
                            new_text[:60] + "..." if len(new_text) > 60 else new_text
                        )
                        response += f'  - "{old_preview}" → "{new_preview}"\n'

                return response

        @self.app.tool(
            description="Permanently delete a wiki page by its numeric ID. This action cannot be undone."
        )
        async def wiki_delete_page(id: int) -> str:
            """Delete a wiki page by ID.

            Args:
                id: Page ID to delete
            """
            self._ensure_writable()

            async with self._wiki_client() as client:
                result = await client.delete_page(page_id=id)

                response = f"✅ Successfully deleted page with ID: {id}\n"
                response_result = result.get("responseResult", {})
                if response_result.get("message"):
                    response += f"**Message:** {response_result['message']}\n"

                return response

        @self.app.tool(
            description="Upload a local file to the wiki asset manager (Wiki.js multipart POST /u). Returns the sanitized filename, asset path, public URL and a ready-to-paste markdown link. Missing folders in folder_path are created on demand. Requires the write:assets permission."
        )
        async def wiki_upload_asset(
            local_path: str,
            folder_path: str | None = None,
            folder_id: int | None = None,
        ) -> str:
            """Upload a local file as a wiki asset.

            Args:
                local_path: Local path of the file to upload (e.g. '/tmp/report.pdf')
                folder_path: Slash-separated asset folder path (e.g. 'team/manuals').
                    Missing folders are created automatically. Wiki.js lowercases
                    folder slugs. Use either folder_path or folder_id, not both.
                folder_id: Numeric asset folder ID (0 = root). Ignored when
                    folder_path is provided.
            """
            if not local_path or not str(local_path).strip():
                raise ValueError("local_path is required.")
            if folder_path and folder_id not in (None, 0):
                raise ValueError(
                    "Provide either 'folder_path' or 'folder_id', not both."
                )

            async with self._wiki_client() as client:
                try:
                    result = await client.upload_asset(
                        folder_id or 0, local_path, folder_path=folder_path
                    )
                except FileNotFoundError as exc:
                    return f"❌ Local file not found: {exc}"

                response = "✅ Upload successful:\n\n"
                response += f"**Filename:** {result['filename']}\n"
                response += f"**MIME type:** {result['mime']}\n"
                response += f"**Asset path:** {result['assetPath']}\n"
                response += f"**URL:** {result['url']}\n"
                response += f"**Markdown:**\n\n{result['markdownLink']}\n"
                response += (
                    "\n**Note:** assets are served with read:assets — anonymous "
                    "(guest) access returns 403 unless the wiki is public."
                )
                return response

        @self.app.tool(
            description="List assets in the wiki asset manager, optionally filtered by folder and kind (ALL, IMAGE, BINARY). Returns id, filename, type, mime and size. Requires the read:assets permission."
        )
        async def wiki_list_assets(
            folder_path: str | None = None,
            folder_id: int | None = None,
            kind: str = "ALL",
        ) -> str:
            """List assets in a folder of the wiki asset manager.

            Args:
                folder_path: Slash-separated asset folder path (e.g. 'team/manuals').
                    Missing folders are created on demand. Use either
                    folder_path or folder_id, not both.
                folder_id: Numeric asset folder ID (0 = root). Ignored when
                    folder_path is provided.
                kind: Asset kind filter — ALL, IMAGE or BINARY (default: ALL)
            """
            if folder_path and folder_id not in (None, 0):
                raise ValueError(
                    "Provide either 'folder_path' or 'folder_id', not both."
                )

            async with self._wiki_client() as client:
                if folder_path:
                    folder_id = await client.asset_folder_id(folder_path)
                folder_id = folder_id or 0

                try:
                    assets = await client.asset_list(folder_id, kind)
                except Exception as exc:
                    raise Exception(
                        f"{exc} (Hint: listing assets requires the read:assets "
                        f"permission on the API key.)"
                    ) from exc

                if not assets:
                    return (
                        f"No assets found in folder {folder_id or 'root'} "
                        f"(kind: {kind})."
                    )

                response = (
                    f"Found {len(assets)} asset(s) in folder "
                    f"{folder_id or 'root'} (kind: {kind}):\n\n"
                )
                for item in assets:
                    response += f"**{item.get('filename', '?')}**\n"
                    response += f"ID: {item.get('id', '?')}\n"
                    response += f"Kind: {item.get('kind', '?')} · MIME: {item.get('mime', '?')}\n"
                    response += f"Size: {item.get('fileSize', 0)} bytes\n"
                    folder = item.get("folder") or {}
                    if folder.get("slug"):
                        response += f"Folder: {folder['slug']}\n"
                    created = item.get("createdAt")
                    if created:
                        response += f"Created: {created}\n"
                    response += "\n"

                return response

        @self.app.tool(
            description="Create an asset folder below a parent folder (or the root). Note: Wiki.js lowercases folder slugs. Requires the write:assets permission."
        )
        async def wiki_create_asset_folder(
            slug: str,
            parent_path: str | None = None,
            parent_id: int = 0,
            name: str | None = None,
        ) -> str:
            """Create a new asset folder.

            Args:
                slug: Folder slug (lowercased by Wiki.js)
                parent_path: Slash-separated path of the parent folder
                    (e.g. 'team/manuals'). Missing parents are created on
                    demand. Use either parent_path or parent_id, not both.
                parent_id: Numeric parent folder ID (0 = root, default). Ignored
                    when parent_path is provided.
                name: Human-readable folder name (optional, defaults to slug)
            """
            if not slug or not str(slug).strip():
                raise ValueError("slug is required.")
            if parent_path and parent_id not in (None, 0):
                raise ValueError(
                    "Provide either 'parent_path' or 'parent_id', not both."
                )

            async with self._wiki_client() as client:
                parent = parent_id or 0
                if parent_path:
                    parent = await client.asset_folder_id(parent_path)

                try:
                    result = await client.asset_create_folder(parent, slug, name)
                except Exception as exc:
                    raise Exception(
                        f"{exc} (Hint: creating asset folders requires the "
                        f"write:assets permission on the API key.)"
                    ) from exc

                response_result = result.get("responseResult", {})
                message = response_result.get("message") or "Asset folder created"
                response = f"✅ {message}\n"
                response += f"**Slug:** {slug.strip().lower()}\n"
                response += f"**Parent folder id:** {parent}\n"
                response += (
                    "**Note:** Wiki.js lowercases folder slugs; this cannot be "
                    "worked around."
                )
                return response

        @self.app.tool(
            description="Rename an asset by its numeric ID. The new filename must keep the same extension as the original. Requires the manage:assets permission."
        )
        async def wiki_rename_asset(asset_id: int, filename: str) -> str:
            """Rename an asset.

            Args:
                asset_id: Numeric asset ID (from wiki_list_assets)
                filename: New filename, including the original extension
                    (e.g. 'report_2024.pdf')
            """
            if not filename or not str(filename).strip():
                raise ValueError("filename is required.")

            async with self._wiki_client() as client:
                try:
                    result = await client.asset_rename(asset_id, filename)
                except Exception as exc:
                    raise Exception(
                        f"{exc} (Hint: renaming assets requires the manage:assets "
                        f"permission on the API key, and the new filename must "
                        f"keep the asset's extension.)"
                    ) from exc

                response_result = result.get("responseResult", {})
                message = response_result.get("message") or "Asset renamed"
                return f"✅ {message}\n**Asset ID:** {asset_id}\n**New filename:** {filename}"

        @self.app.tool(
            description="Permanently delete an asset by its numeric ID. This action cannot be undone. Requires the manage:assets permission."
        )
        async def wiki_delete_asset(asset_id: int) -> str:
            """Delete an asset.

            Args:
                asset_id: Numeric asset ID (from wiki_list_assets)
            """
            async with self._wiki_client() as client:
                try:
                    result = await client.asset_delete(asset_id)
                except Exception as exc:
                    raise Exception(
                        f"{exc} (Hint: deleting assets requires the manage:assets "
                        f"permission on the API key.)"
                    ) from exc

                response_result = result.get("responseResult", {})
                message = response_result.get("message") or "Asset deleted"
                return f"✅ {message}\n**Asset ID:** {asset_id}"

        @self.app.tool(
            description="Move a wiki page to a new path and/or locale. The page retains its numeric ID. After the move, the page is re-read and the path/locale are verified to match the destination; a mismatch (dirty state, e.g. page created in the wrong locale and missing from Git storage) raises a clear error. When destination_locale is omitted, the resolved default locale (WIKIJS_DEFAULT_LOCALE, then the site's primary locale, then 'en') is used."
        )
        async def wiki_move_page(
            id: int,
            destination_path: str,
            destination_locale: str | None = None,
        ) -> str:
            """Move a wiki page to a new path and/or locale.

            Args:
                id: Page ID to move
                destination_path: New path for the page (e.g., 'docs/moved-page')
                destination_locale: New locale for the page. Resolved as
                    WIKIJS_DEFAULT_LOCALE, then the site's primary locale, then
                    'en' when omitted.
            """
            self._ensure_writable()

            async with self._wiki_client() as client:
                # Get the current page info for the response
                current_page = await client.get_page_by_id(id)
                if not current_page:
                    return f"❌ Page with ID {id} not found"

                current_path = current_page.get("path", "Unknown")
                current_locale = current_page.get("locale", "Unknown")

                try:
                    result = await client.move_page(
                        page_id=id,
                        destination_path=destination_path,
                        destination_locale=destination_locale,
                    )
                except Exception as exc:
                    raise Exception(
                        f"{exc}\n"
                        f"Hint: the page may have been created with the wrong "
                        f"locale, leaving it missing from Git storage (a later "
                        f"move/delete then fails with ENOENT). Recreate the page "
                        f"with the correct locale or pass an explicit "
                        f"destination_locale."
                    ) from exc

                response = "✅ Successfully moved page:\n\n"
                response += f"**Title:** {current_page.get('title', 'Unknown')}\n"
                response += f"**From:** {current_path} (locale: {current_locale})\n"
                response += (
                    f"**To:** {destination_path} (locale: "
                    f"{destination_locale or 'resolved default'})\n"
                )
                response += f"**Page ID:** {id}\n"
                response += "**Post-move verification:** ✓ path and locale match the destination.\n"

                response_result = result.get("responseResult", {})
                if response_result.get("message"):
                    response += f"**Message:** {response_result['message']}\n"

                return response

        @self.app.tool(
            description="List all tags used across wiki pages. Returns tag names and IDs. Use this to discover available tags before filtering wiki_list_pages by tag."
        )
        async def wiki_list_tags() -> str:
            """List all tags.

            Returns all tags used across the wiki with their IDs and timestamps.
            """
            async with self._wiki_client() as client:
                tags = await client.list_tags()

                if not tags:
                    return "No tags found"

                response = f"Found {len(tags)} tag(s):\n\n"
                for tag in tags:
                    response += f"**{tag.get('title', tag.get('tag', 'Unknown'))}**\n"
                    response += f"Tag: {tag.get('tag', '')}\n"
                    response += f"ID: {tag.get('id', '')}\n"
                    if tag.get("createdAt"):
                        response += f"Created: {tag['createdAt']}\n"
                    response += "\n"

                return response

        @self.app.tool(
            description="Get Wiki.js site metadata and localization settings, including the default locale and multilingual namespacing configuration. Useful for understanding which wiki instance you are connected to and which locale page operations should use."
        )
        async def wiki_get_site_info() -> str:
            """Get site metadata and localization settings."""
            async with self._wiki_client() as client:
                config = await client.get_site_info()

                if not config:
                    return "Could not retrieve site information"

                response = "**Wiki Site Information:**\n\n"
                if config.get("title"):
                    response += f"**Title:** {config['title']}\n"
                if config.get("description"):
                    response += f"**Description:** {config['description']}\n"
                if config.get("host"):
                    response += f"**Host:** {config['host']}\n"

                localization = config.get("localization", {})
                if localization.get("locale"):
                    response += f"**Default Locale:** {localization['locale']}\n"
                if "namespacing" in localization:
                    namespacing = (
                        "Enabled" if localization["namespacing"] else "Disabled"
                    )
                    response += f"**Multilingual Namespacing:** {namespacing}\n"
                if localization.get("namespaces"):
                    response += f"**Locale Namespaces:** {', '.join(localization['namespaces'])}\n"

                return response

        @self.app.tool(
            description="Get the edit history of a wiki page. Returns a list of versions with timestamps, authors, and change types. Supports pagination via offset_page and offset_size."
        )
        async def wiki_get_history(
            page_id: int,
            offset_page: int = 0,
            offset_size: int = 100,
        ) -> str:
            """Get page edit history.

            Args:
                page_id: Page ID to get history for
                offset_page: Page offset for pagination (default: 0)
                offset_size: Number of entries per page (default: 100)
            """
            async with self._wiki_client() as client:
                history = await client.get_page_history(
                    page_id, offset_page, offset_size
                )

                trail = history.get("trail", [])
                total = history.get("total", 0)

                if not trail:
                    return f"No history found for page ID {page_id}"

                response = (
                    f"Page history for ID {page_id} ({total} total version(s)):\n\n"
                )
                for entry in trail:
                    response += f"**Version {entry.get('versionId', '?')}**\n"
                    response += f"Date: {entry.get('versionDate', 'Unknown')}\n"
                    response += f"Author: {entry.get('authorName', 'Unknown')}\n"
                    response += f"Action: {entry.get('actionType', 'Unknown')}\n"
                    response += "\n"

                return response

        @self.app.tool(
            description="Retrieve a specific historical version of a wiki page. Requires both the page ID and a version ID (obtained from wiki_get_history). Returns the full page content and metadata as they were at that point in time."
        )
        async def wiki_get_version(page_id: int, version_id: int) -> str:
            """Get a specific page version.

            Args:
                page_id: Page ID
                version_id: Version ID (from wiki_get_history)
            """
            async with self._wiki_client() as client:
                version = await client.get_page_version(page_id, version_id)

                if not version:
                    return "Version not found"

                response = f"# {version.get('title', 'Unknown')}\n\n"
                response += f"**Version ID:** {version.get('versionId', '?')}\n"
                response += (
                    f"**Version Date:** {version.get('versionDate', 'Unknown')}\n"
                )
                response += f"**Author:** {version.get('authorName', 'Unknown')}\n"
                response += f"**Action:** {version.get('action', 'Unknown')}\n"
                response += f"**Path:** {version.get('path', 'Unknown')}\n"
                response += f"**Editor:** {version.get('editor', 'Unknown')}\n"
                if version.get("contentType"):
                    response += f"**Content Type:** {version['contentType']}\n"
                if version.get("tags"):
                    response += f"**Tags:** {', '.join(version['tags'])}\n"
                response += "\n---\n\n"
                response += version.get("content", "")

                return response

    async def run_stdio(self):
        """Run the MCP server over stdio."""
        try:
            self.config.validate_config()
            logger.info(f"Starting WikiJS MCP Server for {self.config.url}")
            await self.app.run_stdio_async()
        except Exception as e:
            logger.error(f"Server failed to start: {str(e)}")
            raise

    async def run_streamable_http(self):
        """Run the MCP server over Streamable HTTP."""
        try:
            if self.config.multi_user_auth_enabled:
                self.config.validate_multi_user_auth_config()
            else:
                self.config.validate_config()
            logger.info(
                "Starting WikiJS MCP Server for %s over Streamable HTTP at http://%s:%s%s",
                self.config.url,
                self.config.mcp_host,
                self.config.mcp_port,
                self.config.mcp_path,
            )
            if self.config.multi_user_auth_enabled:
                import uvicorn

                uvicorn_config = uvicorn.Config(
                    self.streamable_http_app(),
                    host=self.config.mcp_host,
                    port=self.config.mcp_port,
                    log_level="info",
                )
                await uvicorn.Server(uvicorn_config).serve()
            else:
                await self.app.run_streamable_http_async()
        except Exception as e:
            logger.error(f"Server failed to start: {str(e)}")
            raise

    async def run(self, transport: Transport = "stdio"):
        """Run the MCP server with the selected transport."""
        if transport == "stdio":
            await self.run_stdio()
        elif transport == "streamable-http":
            await self.run_streamable_http()
        else:
            raise ValueError(
                f"Invalid transport '{transport}'. Must be one of: {', '.join(VALID_TRANSPORTS)}"
            )

    def streamable_http_app(self):
        """Return the SDK-provided Streamable HTTP ASGI app."""
        app = self.app.streamable_http_app()
        if self.config.multi_user_auth_enabled:
            return CloudflareAccessMiddleware(app, self.credential_resolver)
        return app


async def _async_main():
    """Async entry point."""
    logging.basicConfig(level=logging.INFO)

    args = build_arg_parser().parse_args()

    server = WikiJSMCPServer()
    await server.run(args.transport)


def main():
    """Entry point for the wikijs-mcp command."""
    asyncio.run(_async_main())


if __name__ == "__main__":
    main()
