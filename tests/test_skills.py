"""Skills over MCP, without Cronometer credentials or network requests."""

import asyncio
import sys
from pathlib import Path

from mcp import Client, StdioServerParameters
from mcp.extensions.skills.client import SkillsClientExtension

from cronometer_api_mcp import server


def test_food_logging_skill_discovery_and_verified_read(monkeypatch):
    def unexpected_client():
        raise AssertionError("skill discovery must not access Cronometer")

    monkeypatch.setattr(server, "_get_client", unexpected_client)

    async def check():
        async with Client(server.mcp, extensions=[SkillsClientExtension()]) as client:
            caps = client.server_capabilities
            assert "io.modelcontextprotocol/skills" in caps.extensions
            assert caps.resources is not None
            api = client.extension(SkillsClientExtension)
            (skill,) = (await api.list_skills()).skills
            assert skill.name == "food-logging"
            assert skill.uri == "skill://food-logging/SKILL.md"
            assert skill.description
            assert "## Find a match" not in skill.model_dump_json()
            entry = (await api.get_skill(skill.uri)).skill
            assert entry == skill
            (resource,) = entry.resources
            assert resource.uri == skill.uri
            assert resource.digest.startswith("sha256:")
            file = await api.read_file(entry, "SKILL.md")
            path = Path(server.__file__).parent / "skills/food-logging/SKILL.md"
            assert file.content == path.read_bytes()
            assert len(file.content) == resource.size
            for tool in (
                "search_foods",
                "add_custom_food",
                "add_custom_meal",
                "add_recipe",
                "add_food_entry",
            ):
                assert f"`{tool}`" in file.text

    asyncio.run(check())


def test_skill_does_not_bypass_tool_allowlist(tmp_path):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "cronometer_api_mcp.server"],
        env={"CRONOMETER_MCP_TOOLS": "get_my_foods,add_custom_meal"},
        cwd=tmp_path,
    )

    async def check():
        async with Client(params, extensions=[SkillsClientExtension()]) as client:
            api = client.extension(SkillsClientExtension)
            (skill,) = (await api.list_skills()).skills
            assert "only tools listed" in (await api.read_file(skill, "SKILL.md")).text
            tools = (await client.list_tools()).tools
            assert {t.name for t in tools} == {"get_my_foods", "add_custom_meal"}
            denied = await client.call_tool("delete_custom_meal", {})
            assert denied.is_error
            assert "Unknown tool" in denied.content[0].text

    asyncio.run(check())
