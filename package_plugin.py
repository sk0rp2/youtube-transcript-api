"""Build the account plugin from source, binding the reviewed MCP resource URL."""
import argparse
import json
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED
from urllib.parse import urlsplit

parser = argparse.ArgumentParser()
parser.add_argument("resource_url")
parser.add_argument("archive", type=Path)
args = parser.parse_args()
url = urlsplit(args.resource_url)
if url.scheme != "https" or not url.hostname or url.path != "/mcp" or url.username or url.password or url.query or url.fragment:
    parser.error("Expected an HTTPS /mcp URL without credentials, query or fragment")
root = Path(__file__).resolve().parent / "plugin"
servers = {"mcpServers": {"youtube-transcribe": {"type": "streamable-http", "url": args.resource_url}}}
with ZipFile(args.archive, "x", ZIP_DEFLATED, strict_timestamps=False) as archive:
    for path in sorted(root.rglob("*")):
        if path.is_file():
            archive.write(path, path.relative_to(root))
    archive.writestr("mcp.json", json.dumps(servers, indent=2))
    archive.writestr(".mcp.json", json.dumps({"mcpServers": {"youtube-transcribe": {"type": "http", "url": args.resource_url}}}, indent=2))
