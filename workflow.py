"""Four specialist-agent data-quality workflow using OpenAI Agents SDK + local MCP."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from agents import Agent, Runner
from agents.mcp import MCPServerStdio

ROOT = Path(__file__).resolve().parent
MODEL = os.getenv("OPENAI_MODEL", "gpt-6-astra")


async def analyze_with_agents(source_path: Path) -> dict[str, Any]:
    if not os.getenv("OPENAI_API_KEY"):
        raise RuntimeError("Set OPENAI_API_KEY to run the model-backed specialist agents.")
    async with MCPServerStdio(
        name="ClearData MCP",
        params={"command": sys.executable, "args": [str(ROOT / "mcp_server.py"), str(source_path)], "cwd": str(ROOT)},
        client_session_timeout_seconds=120,
    ) as mcp_server:
        profiler = Agent(
            name="Profiler agent", model=MODEL, mcp_servers=[mcp_server],
            instructions=("Profile the uploaded dataset using the MCP inspect_source tool. For SQLite, also call database_metadata. "
                          "Report schema, nulls, duplicates, type/distribution signals, and concrete evidence. Do not invent values."),
        )
        investigator = Agent(
            name="Investigator agent", model=MODEL, mcp_servers=[mcp_server],
            instructions=("Investigate likely data-quality causes. Use MCP inspection as needed. Separate observed facts from hypotheses; "
                          "identify inconsistent categories, suspicious values, and false-positive risks. Never assert a root cause without evidence."),
        )
        sql_agent = Agent(
            name="SQL agent", model=MODEL, mcp_servers=[mcp_server],
            instructions=("Propose dialect-labeled read-only validation SQL and reversible cleanup SQL. For SQLite, check schema via MCP metadata. "
                          "Do not run or suggest executing writes against production. Return candidate operation JSON for CSV QA where appropriate."),
        )
        qa_agent = Agent(
            name="QA agent", model=MODEL, mcp_servers=[mcp_server],
            instructions=("Challenge each finding and proposed fix. For CSV, call validate_proposal with a JSON object containing an operations array "
                          "using only trim_whitespace, normalize_case, drop_exact_duplicates, replace_missing; target only explicit columns. "
                          "For SQLite, use read-only MCP tools only and mark transformations as not applied. Report false-positive risks and preservation results."),
        )
        profile_run = await Runner.run(profiler, "Inspect the active dataset now. Use your MCP tools and return a concise structured profile.", max_turns=5)
        profile = str(profile_run.final_output or "")
        investigator_run = await Runner.run(investigator, f"Dataset profile:\n{profile}\nInvestigate concrete inconsistencies and likely causes using your MCP tools.", max_turns=5)
        investigation = str(investigator_run.final_output or "")
        sql_run = await Runner.run(sql_agent, f"PROFILE:\n{profile}\nINVESTIGATION:\n{investigation}\nPropose checks and candidate fixes.", max_turns=5)
        sql = str(sql_run.final_output or "")
        qa_run = await Runner.run(qa_agent, f"PROFILE:\n{profile}\nINVESTIGATION:\n{investigation}\nPROPOSAL:\n{sql}\nValidate safety with MCP.", max_turns=6)
        qa = str(qa_run.final_output or "")
        return {
            "model": MODEL,
            "agents": [
                {"name": profiler.name, "output": profile},
                {"name": investigator.name, "output": investigation},
                {"name": sql_agent.name, "output": sql},
                {"name": qa_agent.name, "output": qa},
            ],
            "write_access": False,
            "database_policy": "Read-only SQLite; no production write tools are exposed.",
        }
