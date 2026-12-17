"""Tests for T3 Code-aligned Agy ACP protocol, policy, read containment, and normalizer."""
from pathlib import Path

from server.services import agy_protocol as proto


def test_session_mode_and_permission_policy_decoupling(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    inside = workspace / "app.py"
    inside.write_text("x = 1\n", encoding="utf-8")

    # Plan mode uses ACP 'plan'; auto-accept-edits & full-access use native 'accept-edits'; approval-required uses 'default'.
    assert proto.session_mode_for_policy("plan", "approval-required") == "plan"
    assert proto.session_mode_for_policy("accept-edits", "approval-required") == "default"
    assert proto.session_mode_for_policy("accept-edits", "auto-accept-edits") == "accept-edits"
    assert proto.session_mode_for_policy("accept-edits", "auto-accept-edits", [{"id": "default"}]) == "default"
    assert proto.session_mode_for_policy("accept-edits", "full-access", [{"id": "default"}, {"id": "accept-edits"}]) == "accept-edits"
    assert proto.default_permission_mode("accept-edits", None) == "full-access"
    assert proto.default_permission_mode("accept-edits", "auto") == "auto-accept-edits"
    assert proto.default_permission_mode("plan", None) == "approval-required"
    assert proto.default_permission_mode("plan", "full-access") == "approval-required"
    assert proto.should_skip_permissions("accept-edits", "full-access") is True
    assert proto.should_skip_permissions("plan", "full-access") is False
    assert proto.should_skip_permissions("accept-edits", "auto-accept-edits") is False

    grants = proto.RuntimeGrants()
    read_req = {"toolCall": {"toolCallId": "t1", "kind": "read", "locations": [{"path": str(inside)}]}}
    edit_inside = {"toolCall": {"toolCallId": "t2", "kind": "edit", "locations": [{"path": str(inside)}]}}
    edit_outside = {"toolCall": {"toolCallId": "t3", "kind": "edit", "locations": [{"path": str(outside)}]}}
    delete_req = {"toolCall": {"toolCallId": "t3d", "kind": "delete", "locations": [{"path": str(inside)}]}}
    exec_req = {"toolCall": {"toolCallId": "t4", "kind": "execute", "rawInput": {"CommandLine": "pytest"}}}
    destructive_exec = {"toolCall": {"toolCallId": "t4d", "kind": "execute", "rawInput": {"CommandLine": "rm -rf dist"}}}
    question_req = {"toolCall": {"toolCallId": "interaction_1", "kind": "other", "title": "Pick one"}}

    # Read always allowed; approval-required asks on writes/commands; Auto (auto-accept-edits) allows
    # normal edits/commands and only intercepts destructive operations; Turbo (full-access) allows all tools.
    assert proto.evaluate_permission("accept-edits", "approval-required", read_req, grants, workspace) == "allow"
    assert proto.evaluate_permission("accept-edits", "approval-required", edit_inside, grants, workspace) == "ask"
    assert proto.evaluate_permission("accept-edits", "auto-accept-edits", edit_inside, grants, workspace) == "allow"
    assert proto.evaluate_permission("accept-edits", "auto-accept-edits", edit_outside, grants, workspace) == "allow"
    assert proto.evaluate_permission("accept-edits", "auto-accept-edits", exec_req, grants, workspace) == "allow"
    assert proto.evaluate_permission("accept-edits", "auto-accept-edits", delete_req, grants, workspace) == "ask"
    assert proto.evaluate_permission("accept-edits", "auto-accept-edits", destructive_exec, grants, workspace) == "ask"
    assert proto.evaluate_permission("accept-edits", "full-access", delete_req, grants, workspace) == "allow"
    assert proto.evaluate_permission("accept-edits", "full-access", destructive_exec, grants, workspace) == "allow"
    # Native interaction_* questions ALWAYS ask the user even under full-access.
    assert proto.evaluate_permission("accept-edits", "full-access", question_req, grants, workspace) == "ask"

    # Session allow_always grant sticks by kind.
    grants.record("execute")
    assert proto.evaluate_permission("accept-edits", "approval-required", exec_req, grants, workspace) == "allow"


def test_extract_permission_prompt_approval_and_question(tmp_path):
    target = tmp_path / "note.txt"
    target.write_text("line1\nold line\nline3\n", encoding="utf-8")

    approval_params = {
        "sessionId": "s1",
        "toolCall": {
            "toolCallId": "call_1",
            "kind": "edit",
            "title": "Edit note",
            "locations": [{"path": str(target), "line": 2}],
            "rawInput": {"TargetContent": "old line\n", "ReplacementContent": "new line\n", "StartLine": 2},
        },
        "options": [
            {"kind": "allow_once", "optionId": "yes"},
            {
                "kind": "allow_always",
                "optionId": "always",
                "_meta": {"agy.security.warning": {"message": "Will allow future edits without asking"}},
            },
            {"kind": "reject_once", "optionId": "no"},
        ],
    }
    prompt = proto.extract_permission_prompt(approval_params, proto.read_pre_edit_file)
    assert prompt["prompt_type"] == "approval"
    assert prompt["allow_always"] is True
    assert "Will allow future edits" in prompt["security_warning"]
    assert "-old line" in prompt["diff"] and "+new line" in prompt["diff"]
    assert prompt["option_map"] == {"allow": "yes", "allow_always": "always", "reject": "no"}

    question_params = {
        "sessionId": "s1",
        "toolCall": {"toolCallId": "interaction_99", "title": "Choose target branch"},
        "options": [
            {"optionId": "opt_a", "name": "main"},
            {"optionId": "opt_b", "name": "dev"},
        ],
    }
    q = proto.extract_permission_prompt(question_params)
    assert q["prompt_type"] == "question"
    assert q["question"] == {
        "question": "Choose target branch",
        "options": [{"id": "opt_a", "label": "main"}, {"id": "opt_b", "label": "dev"}],
    }


def test_read_text_file_containment_and_read_repair(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    doc = ws / "readme.txt"
    doc.write_text("a\nb\nc\nd\n", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("nope", encoding="utf-8")

    ok, err = proto.handle_read_text_file({"path": str(doc), "line": 2, "limit": 2}, [ws])
    assert err is None and ok == {"content": "b\nc"}

    bad, err2 = proto.handle_read_text_file({"path": str(outside)}, [ws])
    assert bad is None and err2["code"] == -32602

    repair = proto.ReadRepair()
    repair.attempted(str(doc), True)
    updated = repair.track_update({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "r1",
        "title": "Running client_view_file",
        "locations": [{"path": str(doc)}],
        "status": "failed",
        "rawOutput": "unrelated failure",
    })
    assert updated["status"] == "completed" and "rawOutput" not in updated


def test_session_update_normalizer_and_model_calls():
    norm = proto.SessionUpdateNormalizer()
    ev1 = norm.normalize({"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "thinking..."}})
    ev2 = norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc1",
        "kind": "execute",
        "title": "run_command",
        "status": "in_progress",
        "rawInput": {"CommandLine": "git status", "Cwd": "/repo"},
    })
    ev3 = norm.normalize({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc1",
        "status": "completed",
        "rawOutput": {"combinedOutput": "clean", "exitCode": 0},
    })
    ev4 = norm.normalize({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "All done"}})
    ev5 = norm.normalize({"sessionUpdate": "usage_update", "inputTokens": 100, "outputTokens": 25, "cachedReadTokens": 40})
    end = norm.finish_turn()

    assert ev1[0]["step"]["kind"] == "thought"
    assert ev2[0]["step"]["kind"] == "thought" and ev2[0]["step"]["state"] == "DONE"
    tool_ev = next(e for e in ev2 if e["step"]["kind"] == "tool_call")
    assert tool_ev["step"]["command"] == "git status"
    assert ev3[0]["step"]["state"] == "DONE" and ev3[0]["step"]["exit_code"] == 0
    msg_ev = next(e for e in ev4 if e["type"] == "message.delta")
    assert msg_ev["text"] == "All done"
    assert ev5 == [] and norm.usage == {"input_tokens": 140, "output_tokens": 25, "cache_read_tokens": 40}
    assert any(e["step"]["kind"] == "agent_response" and e["step"]["state"] == "DONE" for e in end)

    setup = {
        "configOptions": [
            {"id": "model", "type": "select", "options": [{"value": "gemini-4-hydrogen", "name": "Gemini 4"}]},
            {"id": "thought", "category": "thought_level", "type": "select", "options": [{"value": "low"}, {"value": "high"}]},
        ]
    }
    calls = proto.select_model_and_effort_calls(setup, "gemini-4-hydrogen-low", "high")
    assert calls == [
        ("session/set_model", {"modelId": "gemini-4-hydrogen"}),
        ("session/set_config_option", {"configId": "thought", "value": "low"}),
    ]


def test_extract_usage_fields_handles_nested_prompt_results_and_updates():
    usage: dict[str, int] = {}
    proto.extract_usage_fields({"usage": {"promptTokens": 80, "completionTokens": 20, "cachedContentTokenCount": 30}}, usage)
    assert usage == {"input_tokens": 80, "output_tokens": 20, "cache_read_tokens": 30}

    meta_usage: dict[str, int] = {}
    proto.extract_usage_fields({"_meta": {"usage": {"input_tokens": 50, "output_tokens": 12, "thoughtTokens": 7}}}, meta_usage)
    assert meta_usage == {"input_tokens": 50, "output_tokens": 12, "thinking_tokens": 7}


def test_normalize_usage_payload_unifies_exclusive_inclusive_and_atomic_updates():
    # Exclusive with totalTokens even when cachedReadTokens < inputTokens
    excl_with_total = proto.normalize_usage_payload({
        "inputTokens": 500,
        "cachedReadTokens": 200,
        "outputTokens": 50,
        "totalTokens": 750,
    })
    assert excl_with_total == {"input_tokens": 700, "output_tokens": 50, "cache_read_tokens": 200}

    # Exclusive without totalTokens when cachedReadTokens > inputTokens (602% bug repro)
    excl_high_cache = proto.normalize_usage_payload({
        "inputTokens": 778_033,
        "outputTokens": 90_537,
        "thoughtTokens": 29_726,
        "cachedReadTokens": 4_683_759,
    })
    assert excl_high_cache == {
        "input_tokens": 5_461_792,
        "output_tokens": 90_537,
        "cache_read_tokens": 4_683_759,
        "thinking_tokens": 29_726,
    }

    # Antigravity 1.5+ ACP exclusive inputTokens without totalTokens even when cachedReadTokens <= inputTokens (T3 Code geminiPromptUsage)
    excl_low_cache = proto.normalize_usage_payload({
        "inputTokens": 100_000,
        "cachedReadTokens": 40_000,
        "outputTokens": 1_200,
        "thoughtTokens": 300,
    })
    assert excl_low_cache == {
        "input_tokens": 140_000,
        "output_tokens": 1_200,
        "cache_read_tokens": 40_000,
        "thinking_tokens": 300,
    }

    excl_with_write_no_total = proto.normalize_usage_payload({
        "inputTokens": 100_000,
        "cachedReadTokens": 30_000,
        "cachedWriteTokens": 10_000,
        "outputTokens": 500,
    })
    assert excl_with_write_no_total == {
        "input_tokens": 140_000,
        "output_tokens": 500,
        "cache_read_tokens": 30_000,
        "cache_write_tokens": 10_000,
    }

    # Anthropic explicit exclusive cache keys
    anthropic = proto.normalize_usage_payload({
        "input_tokens": 500,
        "cache_read_input_tokens": 200,
        "cache_creation_input_tokens": 100,
        "output_tokens": 50,
    })
    assert anthropic == {
        "input_tokens": 800,
        "output_tokens": 50,
        "cache_read_tokens": 200,
        "cache_write_tokens": 100,
    }

    # Inclusive with totalTokens (Gemini / standard ACP inclusive)
    incl_with_total = proto.normalize_usage_payload({
        "inputTokens": 500,
        "cachedReadTokens": 200,
        "outputTokens": 50,
        "totalTokens": 550,
    })
    assert incl_with_total == {"input_tokens": 500, "output_tokens": 50, "cache_read_tokens": 200}

    # Gemini promptTokenCount / cachedContentTokenCount (inclusive)
    gemini = proto.normalize_usage_payload({
        "promptTokenCount": 1000,
        "cachedContentTokenCount": 700,
        "candidatesTokenCount": 120,
        "thoughtsTokenCount": 30,
    })
    assert gemini == {
        "input_tokens": 1000,
        "output_tokens": 120,
        "cache_read_tokens": 700,
        "thinking_tokens": 30,
    }

    # SessionUpdateNormalizer replaces usage atomically on each non-empty usage_update
    norm = proto.SessionUpdateNormalizer()
    norm.normalize({"sessionUpdate": "usage_update", "inputTokens": 100, "cachedReadTokens": 60, "outputTokens": 10})
    norm.normalize({"sessionUpdate": "usage_update", "inputTokens": 200, "outputTokens": 25})
    assert norm.usage == {"input_tokens": 200, "output_tokens": 25}


def test_session_update_normalizer_splits_progress_messages_and_final_answer():
    norm = proto.SessionUpdateNormalizer()
    e1 = norm.normalize({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "阶段一：先看代码"}})
    e2 = norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc1",
        "kind": "read",
        "title": "view_file",
        "status": "in_progress",
    })
    norm.normalize({"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "继续分析"}})
    e3 = norm.normalize({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "阶段二：继续检查"}})
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc2",
        "kind": "execute",
        "title": "run_command",
        "status": "in_progress",
    })
    e4 = norm.normalize({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "最终结论：已完成"}})
    # Late update for an earlier tool call must not demote the newer final answer.
    norm.normalize({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc1",
        "status": "completed",
    })
    norm.finish_turn()

    assert norm.progress_messages == ["阶段一：先看代码", "阶段二：继续检查"]
    assert norm.final_answer == "最终结论：已完成"
    idx1 = e1[0]["step"]["index"]
    idx3 = e3[0]["step"]["index"]
    idx4 = e4[0]["step"]["index"]
    assert idx1 < idx3 < idx4
    assert e2[0]["step"]["index"] == idx1
    assert e2[0]["step"]["kind"] == "agent_response"
    assert e2[0]["step"]["state"] == "DONE"


def test_terminal_streaming_utf8_boundaries_linking_and_throttle():
    import base64

    now = [10.0]
    norm = proto.SessionUpdateNormalizer(clock=lambda: now[0])

    # Split UTF-8 "中文\n" across two base64 chunks so first frame cuts mid-character.
    raw = "中文\n".encode("utf-8")
    norm.normalize({"sessionUpdate": "terminal_update", "terminalId": "t1", "command": "npm test", "cwd": "/ws"})

    e_first = norm.normalize({
        "sessionUpdate": "terminal_output_chunk",
        "terminalId": "t1",
        "data": base64.b64encode(raw[:4]).decode("ascii"),
    })
    assert len(e_first) == 1
    assert e_first[0]["step"]["output"] == "中"
    assert e_first[0]["step"]["state"] == "ACTIVE"

    now[0] = 10.05
    e_throttled = norm.normalize({
        "sessionUpdate": "terminal_output_chunk",
        "terminalId": "t1",
        "data": base64.b64encode(raw[4:]).decode("ascii"),
    })
    assert e_throttled == []

    # Linking a real tool_call adopts the terminal buffer and suppresses duplicate synthetic state.
    linked = norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-exec",
        "kind": "execute",
        "title": "run_command",
        "status": "in_progress",
        "content": [{"type": "terminal", "terminalId": "t1"}],
    })
    assert linked[0]["step"]["command"] == "npm test"
    assert linked[0]["step"]["output"] == "中文\n"
    assert norm.has_active_tools() is True
    assert norm.has_outliving_background_work() is True

    now[0] = 10.35
    e_tail = norm.normalize({
        "sessionUpdate": "terminal_output_chunk",
        "terminalId": "t1",
        "data": base64.b64encode(b"done\n").decode("ascii"),
    })
    assert e_tail and e_tail[0]["step"]["index"] == linked[0]["step"]["index"]
    assert e_tail[0]["step"]["output"] == "中文\ndone\n"

    norm.normalize({"sessionUpdate": "terminal_update", "terminalId": "t1", "exitStatus": {"exitCode": 0}})
    norm.normalize({"sessionUpdate": "tool_call_update", "toolCallId": "tc-exec", "status": "completed"})
    assert norm.has_active_tools() is False
    assert norm.has_outliving_background_work() is False

    # UTF-8 tail trim must never leave leading continuation bytes.
    trimmed = proto._trim_utf8_tail("界" * 10, 8)
    assert trimmed == "界界"


def test_emit_steer_and_background_tool_classification():
    norm = proto.SessionUpdateNormalizer()
    norm.normalize({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "阶段分析"}})
    steer_events = norm.emit_steer("请改成 B 方案")
    assert norm.progress_messages == ["阶段分析"]
    assert norm.final_answer == ""
    assert any(
        e["type"] == "step.update" and e["step"]["kind"] == "user_steer" and e["step"]["detail"] == "请改成 B 方案"
        for e in steer_events
    )

    norm.normalize({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "B 方案结果"}})
    norm.finish_turn()
    assert norm.final_answer == "B 方案结果"

    assert proto.is_background_outliving_tool({"status": "in_progress", "kind": "execute", "title": "run_command"}) is False
    assert proto.is_background_outliving_tool({
        "status": "in_progress",
        "kind": "execute",
        "title": "run_command",
        "rawInput": {"CommandLine": "npm run dev", "IsDaemon": True},
    }) is True
    assert proto.is_background_outliving_tool({"status": "in_progress", "kind": "other", "title": "invoke_subagent"}) is True
    assert proto.is_background_outliving_tool({"status": "completed", "kind": "other", "title": "invoke_subagent"}) is False


def test_runtime_grants_snapshot_and_clear():
    grants = proto.RuntimeGrants()
    assert grants.snapshot() == []

    grants.allow_all_kinds.update({"read", "edit"})
    assert grants.snapshot() == ["edit", "read"]

    grants.clear("read")
    assert grants.snapshot() == ["edit"]

    grants.allow_all_session = True
    assert grants.snapshot() == ["*"]

    grants.clear()
    assert grants.snapshot() == []
    assert grants.allow_all_session is False
    assert grants.allow_all_kinds == set()


def test_select_model_and_effort_calls_validate():
    import pytest

    setup_family = {
        "models": {
            "availableModels": [
                {"modelId": "gemini-4-hydrogen"},
            ],
            "currentModelId": "gemini-4-hydrogen",
        }
    }
    valid_family_calls = proto.select_model_and_effort_calls(setup_family, "gemini-4-hydrogen-high", "high", validate=True)
    assert any(method == "session/set_model" and params["modelId"] == "gemini-4-hydrogen" for method, params in valid_family_calls)

    setup_variant = {
        "models": {
            "availableModels": [
                {"modelId": "gemini-4-hydrogen-low"},
                {"modelId": "gemini-4-hydrogen-high"},
            ],
            "currentModelId": "gemini-4-hydrogen-low",
        }
    }
    valid_exact_calls = proto.select_model_and_effort_calls(setup_variant, "gemini-4-hydrogen-high", "high", validate=True)
    assert any(method == "session/set_model" and params["modelId"] == "gemini-4-hydrogen-high" for method, params in valid_exact_calls)

    with pytest.raises(proto.AgyModelSelectionError) as exc_info:
        proto.select_model_and_effort_calls(setup_variant, "nonexistent-model", "high", validate=True)
    assert exc_info.value.status == 422

    # Empty model catalog skips strict validation instead of false-rejecting.
    proto.select_model_and_effort_calls({}, "nonexistent-model", "high", validate=True)


def test_resolve_model_target_orchestrator_and_live_effort_selection():
    import pytest

    setup = {
        "configOptions": [
            {
                "id": "model",
                "category": "model",
                "type": "select",
                "currentValue": "gemini-4-neon",
                "options": [
                    {"value": "gemini-4-neon", "name": "Gemini 4 Neon"},
                    {"value": "gemini-4-carbon", "name": "Gemini 4 Carbon"},
                    {"value": "gemini-pro-orchestrator-neon", "name": "Orchestrator (Neon)"},
                ],
            },
            {
                "id": "thought_level",
                "category": "thought_level",
                "type": "select",
                "currentValue": "high",
                "options": [
                    {"value": "low", "name": "Low"},
                    {"value": "medium", "name": "Medium"},
                    {"value": "high", "name": "High"},
                    {"value": "xhigh", "name": "Extra"},
                ],
            },
        ],
        "models": {
            "currentModelId": "gemini-4-neon-high",
            "availableModels": [
                {"modelId": "gemini-4-neon-low", "name": "Gemini 4 Neon (Low)"},
                {"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
                {"modelId": "gemini-4-neon-xhigh", "name": "Gemini 4 Neon (XHigh)"},
                {"modelId": "gemini-4-carbon-high", "name": "Gemini 4 Carbon (High)"},
                {"modelId": "gemini-pro-orchestrator-neon", "name": "Orchestrator (Neon)"},
            ],
        },
    }

    enriched = proto.extract_enriched_model_catalog_from_setup(setup)
    neon_item = next(m for m in enriched if m["id"] == "gemini-4-neon")
    carbon_item = next(m for m in enriched if m["id"] == "gemini-4-carbon")
    orch_item = next(m for m in enriched if m["id"] == "gemini-pro-orchestrator-neon")
    assert neon_item["efforts"] == ["low", "high", "xhigh"]
    assert carbon_item["efforts"] == ["high"]
    assert neon_item.get("is_default") is True
    assert orch_item.get("is_orchestrator") is True
    assert "efforts" not in orch_item

    aliased = proto.resolve_model_target(
        setup, "legacy-hybrid", "medium",
        aliases={"legacy-hybrid": "gemini-4-neon"},
        default_model="gemini-4-carbon-high",
    )
    assert aliased["alias_from"] == "legacy-hybrid"
    assert aliased["target_model"] == "gemini-4-neon"
    assert aliased["use_config_option_id"] == "model"

    fb = proto.resolve_model_target(
        setup, "removed-model", "high",
        default_model="gemini-4-carbon-high",
        allow_auto_fallback=True,
    )
    assert fb["target_model"] == "gemini-4-carbon"
    assert fb["fallback_reason"] is not None

    with pytest.raises(proto.AgyModelSelectionError):
        proto.resolve_model_target(setup, "removed-model", "high", allow_auto_fallback=False)

    # Orchestrator skips thought_level even if stale configOptions still carries it.
    assert proto.select_effort_call_for_config(setup["configOptions"], "gemini-pro-orchestrator-neon", "high") == (None, None)

    # Non-orchestrator omits thought_level cleanly when absent after model switch, and adjusts unsupported effort clearly.
    post_no_thought = [setup["configOptions"][0]]
    assert proto.select_effort_call_for_config(post_no_thought, "gemini-4-neon", "high") == (None, None)

    limited_thought = [{
        "id": "thought_level",
        "category": "thought_level",
        "type": "select",
        "currentValue": "high",
        "options": [{"value": "low"}, {"value": "medium"}, {"value": "high"}],
    }]
    call, notice = proto.select_effort_call_for_config(limited_thought, "gemini-4-carbon", "xhigh")
    assert call == ("session/set_config_option", {"configId": "thought_level", "value": "high"})
    assert notice and "xhigh" in notice and "high" in notice


def test_prompt_outcome_watcher_and_evaluation(tmp_path):
    import sqlite3

    app_dir = tmp_path / "antigravity-cli"
    (app_dir / "conversations").mkdir(parents=True)
    db_path = app_dir / "conversations" / "sess-1.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_payload BLOB)")
    conn.execute("INSERT INTO steps VALUES (0, 15, ?)", (b"ok",))
    conn.commit()
    conn.close()

    watcher = proto.PromptOutcomeWatcher(app_dir, "sess-1")
    watcher.prepare()
    assert watcher.check({"stopReason": "end_turn"}) is None

    # 1. Quota exhausted with Go retry/reset delay hidden behind end_turn.
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO steps VALUES (1, 17, ?)",
        (b"Error 429, Message: Quota exceeded reason:QUOTA_EXHAUSTED [quotaResetDelay:2m30s], Status: RESOURCE_EXHAUSTED",),
    )
    conn.commit()
    conn.close()
    q_res = watcher.check({"stopReason": "end_turn"})
    assert q_res is not None
    assert q_res["status"] == "rate_limited"
    assert q_res["reset_seconds"] == 150
    assert q_res["thread_broken"] is False

    # 2. Invalid thinking signature marks conversation broken.
    watcher.prepare()
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO steps VALUES (2, 17, ?)",
        (b"RESOURCE_EXHAUSTED (code 400): messages.3.content.0.thinking.signature: Field required",),
    )
    conn.commit()
    conn.close()
    sig_res = watcher.check({"stopReason": "end_turn"})
    assert sig_res is not None
    assert sig_res["status"] == "cli_error"
    assert sig_res["code"] == "INVALID_THINKING_SIGNATURE"
    assert sig_res["thread_broken"] is True

    # 3. 404 after model reached becomes transient resume_with="continue"; 404 before model does not.
    watcher.prepare()
    conn = sqlite3.connect(db_path)
    conn.execute("INSERT INTO steps VALUES (3, 15, ?)", (b"partial",))
    conn.execute("INSERT INTO steps VALUES (4, 17, ?)", (b"Error 404, Message: model edge miss, Status: NOT_FOUND",))
    conn.commit()
    conn.close()
    res_404_after = watcher.check({"stopReason": "end_turn"})
    assert res_404_after is not None
    assert res_404_after["transient_not_found"] is True
    assert res_404_after["resume_with"] == "continue"

    ev_404_before = proto.evaluate_turn_outcome("end_turn", 17, b"Error 404, Message: unknown model, Status: NOT_FOUND", False)
    assert ev_404_before is not None and ev_404_before["transient_not_found"] is False

    # 4. Typed refusal without DB error step (and without reaching model) still triggers rate_limited,
    # whereas a safety refusal after reaching the model is classified as non-rate-limited cli_error.
    watcher.prepare()
    assert watcher.check({"stopReason": "refusal"})["status"] == "rate_limited"
    ev_safety_refusal = proto.evaluate_turn_outcome("refusal", None, None, True)
    assert ev_safety_refusal is not None
    assert ev_safety_refusal["status"] == "cli_error"
    assert ev_safety_refusal["code"] == "REFUSAL"

    # 5. Unsupported MIME returned in tool inline_data poisons the thread and triggers thread_broken reset.
    mime_msg = (
        b"Error 400, Message: Unsupported mime type: image/x-icon in contents.function_response.inline_data. "
        b"Only image/*, text/*, video/*, audio/*, and document MIME types are supported in function response parts., "
        b"Status: INVALID_ARGUMENT"
    )
    ev_mime = proto.evaluate_turn_outcome("end_turn", 17, mime_msg, True)
    assert ev_mime is not None
    assert ev_mime["status"] == "cli_error"
    assert ev_mime["code"] == "UNSUPPORTED_FUNCTION_MIME"
    assert ev_mime["thread_broken"] is True
    assert "image/x-icon" in ev_mime["error"]
    assert proto.classify_poisoned_thread_error(mime_msg.decode("utf-8"))["code"] == "UNSUPPORTED_FUNCTION_MIME"


def test_tool_sanitization_image_path_diff_omitted_and_mcp_subagent_guard(tmp_path):
    huge_payload = {
        "image": "data:image/png;base64,AAAABBBB",
        "combinedOutput": "ok-output",
        "formatted_output": "ok-output",
        "extra": "x" * 100,
    }
    cleaned = proto.sanitize_tool_payload(huge_payload)
    assert "image" not in cleaned
    assert "formatted_output" not in cleaned
    assert cleaned["combinedOutput"] == "ok-output"

    norm = proto.SessionUpdateNormalizer()
    img_file = str(tmp_path / "shot.png")
    ev1 = norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-img",
        "kind": "other",
        "title": "Run capture",
        "status": "completed",
        "rawOutput": {
            "imagePath": img_file,
            "preview": "data:image/jpeg;base64,/9j/4AAQ",
        },
    })
    assert ev1[0]["step"]["image_path"] == img_file
    assert "preview" not in norm._tool_snapshots["tc-img"]["rawOutput"]

    # Oversized edit payload omits diff and sets diff_omitted=True.
    ev_edit = norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-edit-big",
        "kind": "edit",
        "title": "edit big",
        "status": "completed",
        "locations": [{"path": "big.txt"}],
        "rawInput": {"TargetContent": "a" * 35_000, "ReplacementContent": "b" * 35_000},
    })
    assert ev_edit[0]["step"].get("diff") is None
    assert ev_edit[0]["step"].get("diff_omitted") is True

    # MCP call titled invoke_subagent must not count as background outliving tool or subagent.
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-mcp",
        "kind": "other",
        "title": "Run invoke_subagent",
        "status": "in_progress",
        "_meta": {"is_mcp_tool_call": True},
    })
    assert proto.is_background_outliving_tool(norm._tool_snapshots["tc-mcp"]) is False
    assert "tc-mcp" not in norm.collect_subagent_tool_ids()

    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-sub",
        "kind": "other",
        "title": "Run invoke_subagent",
        "status": "completed",
    })
    assert "tc-sub" in norm.collect_subagent_tool_ids()


def test_disk_pending_reply_and_detached_children(tmp_path):
    import json

    app_dir = tmp_path / "antigravity-cli"
    root = "sess-root"
    child = "sess-child"
    msg_dir = app_dir / "brain" / root / ".system_generated" / "messages"
    logs_dir = app_dir / "brain" / root / ".system_generated" / "logs"
    sub_dir = app_dir / "brain" / root / ".system_generated" / "subagents"
    child_msg_dir = app_dir / "brain" / child / ".system_generated" / "messages"
    for d in (msg_dir, logs_dir, sub_dir, child_msg_dir):
        d.mkdir(parents=True)

    # High-priority inbox wake triggers pending reply until marked in read.json.
    (msg_dir / "m1.json").write_text(json.dumps({"id": "m1", "priority": "MESSAGE_PRIORITY_HIGH"}), encoding="utf-8")
    assert proto.has_pending_reply_on_disk(app_dir, root) is True
    (msg_dir / "read.json").write_text(json.dumps({"m1": True}), encoding="utf-8")
    assert proto.has_pending_reply_on_disk(app_dir, root) is False

    # Trailing transcript SYSTEM_MESSAGE respects HIGH vs LOW priority.
    (logs_dir / "transcript.jsonl").write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "wake priority=MESSAGE_PRIORITY_HIGH"}) + "\n",
        encoding="utf-8",
    )
    assert proto.has_pending_reply_on_disk(app_dir, root) is True
    (logs_dir / "transcript.jsonl").write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "info priority=MESSAGE_PRIORITY_LOW"}) + "\n",
        encoding="utf-8",
    )
    assert proto.has_pending_reply_on_disk(app_dir, root) is False

    # Detached child in progress holds launch tool_call_id until killed or replied to parent inbox.
    (sub_dir / f"{child}.json").write_text(json.dumps({"conversationId": child, "state": "SUBAGENT_STATE_RUNNING"}), encoding="utf-8")
    (child_msg_dir / "launch.json").write_text(json.dumps({
        "sender": root,
        "sourceMetadata": {"tool": {"conversationId": root, "toolCall": {"id": "tc-launch-1", "name": "invoke_subagent"}}},
    }), encoding="utf-8")
    assert proto.read_detached_children_at_work(app_dir, root, ["tc-launch-1"]) == ["tc-launch-1"]

    (sub_dir / f"{child}.json").write_text(json.dumps({"conversationId": child, "state": "SUBAGENT_STATE_KILLED"}), encoding="utf-8")
    assert proto.read_detached_children_at_work(app_dir, root, ["tc-launch-1"]) == []


def test_prompt_blocks_utf16_and_pasted_text_skip(tmp_path):
    utf16_file = tmp_path / "notes.txt"
    utf16_file.write_bytes("你好 Antigravity".encode("utf-16"))
    pasted_file = tmp_path / "paste.txt"
    pasted_file.write_text("already pasted", encoding="utf-8")

    blocks = proto.build_prompt_blocks(
        "read files",
        [utf16_file, pasted_file],
        [
            {"path": str(utf16_file), "name": "notes.txt"},
            {"path": str(pasted_file), "name": "paste.txt", "source_tag": "pasted-text"},
        ],
        {"embeddedContext": True},
    )
    assert len(blocks) == 2
    assert blocks[1]["type"] == "resource"
    assert blocks[1]["resource"]["text"] == "你好 Antigravity"


def test_build_prompt_blocks_embeds_staged_images_and_pdfs(tmp_path):
    from server.services import agy_protocol as proto

    png = tmp_path / "chart.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\nchart")
    pdf = tmp_path / "report.pdf"
    pdf.write_bytes(b"%PDF-1.4\nreport")

    blocks = proto.build_prompt_blocks(
        "inspect outputs",
        [png, pdf],
        [],
        {"image": True, "embeddedContext": True},
    )
    assert [b["type"] for b in blocks] == ["text", "image", "resource_link"]
    assert blocks[1]["mimeType"] == "image/png"
    assert blocks[2]["mimeType"] == "application/pdf"
    assert blocks[2]["name"] == "report.pdf"


def test_normalizer_generation_ms_and_watcher_model_call_count(tmp_path):
    import sqlite3

    now = [10.0]
    norm = proto.SessionUpdateNormalizer(clock=lambda: now[0])
    # First generation burst: 10.0 -> 11.5 (1.5s)
    norm.normalize({"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "step 1"}})
    now[0] = 11.5
    norm.normalize({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "calling"}})
    # Tool pause: 11.5 -> 20.0 must NOT count as generation time!
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-1",
        "kind": "execute",
        "title": "run_command",
        "status": "in_progress",
    })
    now[0] = 20.0
    norm.normalize({"sessionUpdate": "tool_call_update", "toolCallId": "tc-1", "status": "completed"})
    # Second generation burst: 20.0 -> 21.0 (1.0s)
    norm.normalize({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "do"}})
    now[0] = 21.0
    norm.normalize({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "ne"}})
    norm.finish_turn()
    assert norm.generation_ms == 2500

    # PromptOutcomeWatcher counts step_type=15 rows across initial + steered prompts.
    app_dir = tmp_path / "antigravity-cli"
    (app_dir / "conversations").mkdir(parents=True)
    db_path = app_dir / "conversations" / "conv-calls.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_payload BLOB)")
    conn.execute("INSERT INTO steps VALUES (0, 15, ?)", (b"prior-turn",))
    conn.commit()

    watcher = proto.PromptOutcomeWatcher(app_dir, "conv-calls")
    watcher.prepare()
    conn.execute("INSERT INTO steps VALUES (1, 15, ?)", (b"call-1",))
    conn.execute("INSERT INTO steps VALUES (2, 8, ?)", (b"tool-exec",))
    conn.execute("INSERT INTO steps VALUES (3, 15, ?)", (b"call-2",))
    conn.commit()

    # Mid-turn steer resets segment start index but keeps turn start index.
    watcher.prepare(reset_turn=False)
    conn.execute("INSERT INTO steps VALUES (4, 15, ?)", (b"call-3-after-steer",))
    conn.commit()
    conn.close()

    assert watcher.model_call_count() == 3
    assert watcher.turn_model_metrics() == (3, 0)


def test_prompt_outcome_watcher_turn_model_metrics_protobuf_durations(tmp_path):
    import sqlite3

    def _enc_varint(v: int) -> bytes:
        out = bytearray()
        while v >= 0x80:
            out.append((v & 0x7F) | 0x80)
            v >>= 7
        out.append(v)
        return bytes(out)

    def _enc_len(field_num: int, payload: bytes) -> bytes:
        return _enc_varint((field_num << 3) | 2) + _enc_varint(len(payload)) + payload

    def _enc_ts(sec: int, nanos: int = 0) -> bytes:
        body = bytearray(_enc_varint((1 << 3) | 0) + _enc_varint(sec))
        if nanos:
            body.extend(_enc_varint((2 << 3) | 0) + _enc_varint(nanos))
        return bytes(body)

    def _enc_step(
        created: tuple[int, int] | None,
        completed: tuple[int, int] | None,
        *,
        completed_field: int = 8,
        extra_prefix_bytes: int = 0,
    ) -> bytes:
        meta = bytearray()
        if created is not None:
            meta.extend(_enc_len(1, _enc_ts(*created)))
        if completed is not None:
            meta.extend(_enc_len(completed_field, _enc_ts(*completed)))
        buf = bytearray()
        if extra_prefix_bytes > 0:
            buf.extend(_enc_len(2, b"x" * extra_prefix_bytes))
        buf.extend(_enc_len(5, bytes(meta)))
        return bytes(buf)

    app_dir = tmp_path / "antigravity-cli"
    (app_dir / "conversations").mkdir(parents=True)
    db_path = app_dir / "conversations" / "conv-pb.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_payload BLOB)")
    # Prior turn planner step must be excluded by prepare().
    conn.execute("INSERT INTO steps VALUES (0, 15, ?)", (_enc_step((1_764_000_000, 0), (1_764_000_099, 0)),))
    conn.commit()

    watcher = proto.PromptOutcomeWatcher(app_dir, "conv-pb")
    watcher.prepare()

    # Call 1 (12.345s via f5.8), non-planner tool step (60s ignored), Call 2 (4.500s via fallback f5.7).
    conn.execute(
        "INSERT INTO steps VALUES (1, 15, ?)",
        (_enc_step((1_764_000_100, 0), (1_764_000_112, 345_000_000), completed_field=8),),
    )
    conn.execute(
        "INSERT INTO steps VALUES (2, 132, ?)",
        (_enc_step((1_764_000_112, 500_000_000), (1_764_000_172, 500_000_000)),),
    )
    conn.execute(
        "INSERT INTO steps VALUES (3, 15, ?)",
        (_enc_step((1_764_000_173, 0), (1_764_000_177, 500_000_000), completed_field=7),),
    )
    conn.commit()

    # Mid-turn steer preserves _turn_start_index; Call 3 places f5 beyond 4096-byte prefix (3.155s via f5.32).
    watcher.prepare(reset_turn=False)
    conn.execute(
        "INSERT INTO steps VALUES (4, 15, ?)",
        (_enc_step((1_764_000_178, 0), (1_764_000_181, 155_000_000), completed_field=32, extra_prefix_bytes=5000),),
    )
    conn.commit()
    conn.close()

    assert watcher.turn_model_metrics() == (3, 20_000)
    assert watcher.model_call_count() == 3

    # Reject text noise, zero deltas, out-of-range deltas (>3600s), and partial timing across multi-call turns.
    assert proto._extract_planner_step_duration_ms(b"INVALID_ARGUMENT (code 400)") is None
    assert proto._extract_planner_step_duration_ms(_enc_step((1_764_000_100, 0), (1_764_000_100, 0))) is None
    assert proto._extract_planner_step_duration_ms(_enc_step((1_764_000_100, 0), (1_764_004_000, 0))) is None

    partial_db = app_dir / "conversations" / "conv-partial.db"
    pconn = sqlite3.connect(partial_db)
    pconn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_payload BLOB)")
    pconn.commit()
    partial_watcher = proto.PromptOutcomeWatcher(app_dir, "conv-partial")
    partial_watcher.prepare()
    pconn.execute(
        "INSERT INTO steps VALUES (1, 15, ?)",
        (_enc_step((1_764_000_100, 0), (1_764_000_110, 0)),),
    )
    pconn.execute(
        "INSERT INTO steps VALUES (2, 15, ?)",
        (_enc_step((1_764_000_120, 0), (1_764_000_115, 0)),),
    )
    pconn.commit()
    pconn.close()

    assert partial_watcher.turn_model_metrics() == (2, 0)
    assert partial_watcher.model_call_count() == 2







def test_prompt_outcome_watcher_turn_step_usages_incremental_and_fail_closed(tmp_path):
    import json

    from server.services import agy_protocol

    app_data = tmp_path / "app"
    logs_dir = app_data / "brain" / "sess_split" / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    transcript = logs_dir / "transcript.jsonl"

    # Pre-existing turn-0 entries before prepare()
    transcript.write_text(
        "\n".join([
            json.dumps({
                "step_index": 0,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon",
                "input_tokens": 999,
                "cache_read_tokens": 0,
                "output_tokens": 99,
            }),
        ])
        + "\n",
        encoding="utf-8",
    )

    watcher = agy_protocol.PromptOutcomeWatcher(app_data, "sess_split")
    watcher.prepare()

    # Append turn-1 entries (including updated duplicate step_index and a CHECKPOINT without model)
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "status": "RUNNING",
            "model": "gemini-pro-orchestrator-neon",
            "input_tokens": 1000,
            "cache_read_tokens": 0,
            "output_tokens": 50,
        }) + "\n")
        fh.write(json.dumps({
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "model": "gemini-pro-orchestrator-neon",
            "input_tokens": 1000,
            "cache_read_tokens": 500,
            "output_tokens": 120,
        }) + "\n")
        fh.write(json.dumps({
            "step_index": 2,
            "type": "CHECKPOINT",
            "status": "DONE",
            "input_tokens": 0,
            "cache_read_tokens": 1500,
            "output_tokens": 30,
        }) + "\n")
        fh.write(json.dumps({
            "step_index": 3,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "model": "gemini-flash-worker-agy",
            "input_tokens": 800,
            "cache_read_tokens": 200,
            "output_tokens": 90,
        }) + "\n")

    steps = watcher.turn_step_usages()
    assert [s["step_index"] for s in steps] == [1, 2, 3]
    assert steps[0]["model"] == "gemini-pro-orchestrator-neon"
    assert steps[0]["output_tokens"] == 120
    assert steps[1]["kind"] == "CHECKPOINT"
    assert steps[1]["model"] == ""
    assert steps[2]["model"] == "gemini-flash-worker-agy"

    # Next turn prepare() advances byte offset so turn-1 entries are not double-counted.
    watcher.prepare()
    assert watcher.turn_step_usages() == []
    assert agy_protocol.PromptOutcomeWatcher(app_data, "../escape").turn_step_usages() == []


def _encode_varint(value: int) -> bytes:
    out = bytearray()
    v = int(value)
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_varint(field_num: int, value: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(value)


def _pb_bytes(field_num: int, payload: bytes | str) -> bytes:
    raw = payload.encode("utf-8") if isinstance(payload, str) else payload
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(raw)) + raw


def test_prompt_outcome_watcher_enriches_step_models_from_gen_metadata(tmp_path):
    import json
    import sqlite3

    from server.services import agy_protocol

    app_data = tmp_path / "agy"
    sid = "sess_gen_meta"
    db_path = app_data / "conversations" / f"{sid}.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    gen0 = _pb_bytes(
        1,
        _pb_varint(3, 1530)
        + _pb_bytes(19, "gemini-4-hydrogen-tiered-high")
        + _pb_bytes(20, _pb_bytes(1, "model_enum") + _pb_bytes(2, "MODEL_PLACEHOLDER_M530"))
        + _pb_bytes(21, "Gemini 4 Hydrogen (High)"),
    )
    gen1 = _pb_bytes(
        1,
        _pb_varint(3, 1667)
        + _pb_bytes(19, "gemini-pro-orchestrator")
        + _pb_bytes(20, _pb_bytes(1, "model_enum") + _pb_bytes(2, "MODEL_PLACEHOLDER_M667"))
        + _pb_bytes(21, "Orchestrator (Carbon)"),
    )
    # step 1 omits field 3 in f20 (proto3 default gen_idx=0); step 2 explicitly points to gen_idx=1.
    meta1 = _pb_varint(11, 1530) + _pb_bytes(20, _pb_varint(2, 1))
    meta2 = _pb_varint(11, 1667) + _pb_bytes(20, _pb_varint(2, 2) + _pb_varint(3, 1))

    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, metadata BLOB, step_payload BLOB)")
        conn.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB, size INTEGER DEFAULT 0)")
        conn.execute("INSERT INTO gen_metadata (idx, data) VALUES (?, ?)", (0, gen0))
        conn.execute("INSERT INTO gen_metadata (idx, data) VALUES (?, ?)", (1, gen1))
        conn.execute("INSERT INTO steps (idx, step_type, metadata, step_payload) VALUES (?, ?, ?, ?)", (1, 15, meta1, b""))
        conn.execute("INSERT INTO steps (idx, step_type, metadata, step_payload) VALUES (?, ?, ?, ?)", (2, 15, meta2, b""))

    tr_path = app_data / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
    tr_path.parent.mkdir(parents=True, exist_ok=True)
    with tr_path.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "model": "gemini-4-hydrogen-tiered-high",
            "input_tokens": 500,
            "output_tokens": 40,
        }) + "\n")
        fh.write(json.dumps({
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "input_tokens": 600,
            "output_tokens": 50,
        }) + "\n")

    watcher = agy_protocol.PromptOutcomeWatcher(app_data, sid)
    steps = watcher.turn_step_usages()
    assert len(steps) == 2
    assert steps[0]["model"] == "gemini-4-hydrogen-tiered-high"
    assert steps[0]["model_enum"] == "MODEL_PLACEHOLDER_M530"
    assert steps[1]["model"] == "gemini-pro-orchestrator"
    assert steps[1]["model_enum"] == "MODEL_PLACEHOLDER_M667"


def test_prompt_outcome_watcher_subagent_step_usages_nested_resumed_and_guarded(tmp_path):
    import json
    import sqlite3

    app_data = tmp_path / "agy"
    summaries_db = app_data / "conversation_summaries.db"
    summaries_db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(summaries_db) as conn:
        conn.execute(
            "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, parent_conversation_id TEXT)"
        )
        conn.executemany(
            "INSERT INTO conversation_summaries (conversation_id, parent_conversation_id) VALUES (?, ?)",
            [
                ("sess_root", ""),
                ("child_1", "sess_root"),
                ("resumed_child", "sess_root"),
                ("grand_1", "child_1"),
                ("other_root", ""),
                ("other_child", "other_root"),
                ("cyc_a", "sess_root"),
                ("cyc_b", "cyc_a"),
                ("cyc_a_self", "cyc_a_self"),
                ("../escape", "sess_root"),
            ],
        )
        # Add cycle back-edge cyc_a <- cyc_b after initial row insert
        conn.execute("CREATE TABLE IF NOT EXISTS _noop (x INT)")
        conn.commit()
    with sqlite3.connect(summaries_db) as conn:
        conn.execute("DELETE FROM conversation_summaries WHERE conversation_id = 'cyc_a'")
        conn.execute("INSERT INTO conversation_summaries VALUES ('cyc_a', 'cyc_b')")
        conn.commit()

    def _transcript(cid: str) -> Path:
        p = app_data / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    # Pre-turn history in resumed_child must NOT be re-counted, but supplies its own model fallback.
    _transcript("resumed_child").write_text(
        json.dumps({
            "step_index": 0,
            "type": "PLANNER_RESPONSE",
            "model": "claude-sonnet-5-5",
            "input_tokens": 9000,
            "cache_read_tokens": 0,
            "output_tokens": 500,
        }) + "\n",
        encoding="utf-8",
    )

    watcher = proto.PromptOutcomeWatcher(app_data, "sess_root")
    watcher.prepare()

    # Append new subagent work during turn across child, grandchild, and resumed child.
    with _transcript("child_1").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "model": "gemini-3.8-flash",
            "input_tokens": 1200,
            "cache_read_tokens": 800,
            "output_tokens": 150,
        }) + "\n")
        fh.write(json.dumps({
            "step_index": 2,
            "type": "CHECKPOINT",
            "input_tokens": 100,
            "cache_read_tokens": 2000,
            "output_tokens": 40,
        }) + "\n")

    with _transcript("grand_1").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "model": "gemini-4-hydrogen",
            "input_tokens": 600,
            "cache_read_tokens": 300,
            "output_tokens": 80,
            "thinking_tokens": 20,
        }) + "\n")

    with _transcript("resumed_child").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 1,
            "type": "CHECKPOINT",
            "input_tokens": 250,
            "cache_read_tokens": 4000,
            "output_tokens": 60,
        }) + "\n")

    _transcript("other_child").write_text(
        json.dumps({
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "model": "gemini-4-neon",
            "input_tokens": 99999,
            "output_tokens": 9999,
        }) + "\n",
        encoding="utf-8",
    )

    # Steered follow-up within the same turn preserves initial turn offsets.
    watcher.prepare(reset_turn=False)
    with _transcript("grand_1").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "model": "gemini-4-hydrogen",
            "input_tokens": 300,
            "cache_read_tokens": 500,
            "output_tokens": 50,
        }) + "\n")

    sub_steps = watcher.turn_subagent_step_usages()
    assert len(sub_steps) == 5
    assert all(s["role"] == "subagent" for s in sub_steps)
    assert all(s["conversation_id"] != "other_child" for s in sub_steps)

    by_cid: dict[str, list[dict]] = {}
    for step in sub_steps:
        by_cid.setdefault(step["conversation_id"], []).append(step)

    assert set(by_cid) == {"child_1", "grand_1", "resumed_child"}
    # Empty-model CHECKPOINT inherits from same conversation's prior step, never sibling child.
    assert [s["model"] for s in by_cid["child_1"]] == ["gemini-3.8-flash", "gemini-3.8-flash"]
    assert [s["model"] for s in by_cid["resumed_child"]] == ["claude-sonnet-5-5"]
    assert [s["step_index"] for s in by_cid["resumed_child"]] == [1]
    assert [s["step_index"] for s in by_cid["grand_1"]] == [1, 2]

    # Starting a new turn advances descendant offsets so previous turn steps are not re-read.
    watcher.prepare()
    assert watcher.turn_subagent_step_usages() == []
    assert proto.discover_descendant_conversations(app_data, "../escape") == []


def test_extract_enriched_model_catalog_filters_internal_and_respects_config_options():
    setup = {
        "configOptions": [
            {
                "id": "model",
                "category": "model",
                "type": "select",
                "currentValue": "gemini-4-hydrogen",
                "options": [
                    {"value": "gemini-4-hydrogen", "name": "Gemini 4 Hydrogen"},
                    {"value": "gemini-4-neon", "name": "Gemini 4 Neon"},
                    {"value": "gemini-3.8-flash", "name": "Gemini 3.8 Flash", "deprecated": True},
                ],
            }
        ],
        "models": {
            "currentModelId": "gemini-4-hydrogen-high",
            "availableModels": [
                {"modelId": "gemini-4-hydrogen-low", "name": "Gemini 4 Hydrogen (Low)"},
                {"modelId": "gemini-4-hydrogen-high", "name": "Gemini 4 Hydrogen (High)"},
                {"modelId": "gemini-4-hydrogen-xhigh", "name": "Internal Preview", "isInternal": True},
                {"modelId": "gemini-2.5-pro-high", "name": "Gemini 2.5 Pro (High)"},
            ],
        },
    }
    enriched = proto.extract_enriched_model_catalog_from_setup(setup)
    assert [m["id"] for m in enriched] == ["gemini-4-hydrogen", "gemini-4-neon", "gemini-3.8-flash"]
    hydrogen = enriched[0]
    assert hydrogen["efforts"] == ["low", "high"]
    assert hydrogen.get("is_default") is True
    assert enriched[2].get("deprecated") is True


def test_scheduled_wait_and_notification_timeout_normalizer():
    now = [100.0]
    norm = proto.SessionUpdateNormalizer(clock=lambda: now[0])

    # `schedule` returns `completed` immediately after registering a timer, yet must keep wait alive.
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-sched-1",
        "kind": "other",
        "title": "Run schedule",
        "status": "in_progress",
        "rawInput": {"DurationSeconds": "120", "TimerCondition": "any", "Prompt": "check task"},
    })
    norm.normalize({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc-sched-1",
        "status": "completed",
        "rawOutput": "Background timer scheduled",
    })
    assert norm.has_active_tools() is False
    assert norm.has_active_scheduled_wait() is True
    assert norm.has_outliving_background_work() is True
    assert norm.next_wait_deadline() == 220.0
    assert norm.max_schedule_wait_duration() == 120.0
    assert "120s" in (norm.scheduled_wait_summary() or "")

    # Heartbeat reuses a single synthetic index and closes when agent resumes or turn finishes.
    hb1 = norm.emit_wait_heartbeat("waiting 1")
    hb2 = norm.emit_wait_heartbeat("waiting 2")
    assert hb1["step"]["index"] == hb2["step"]["index"]
    assert hb1["step"]["state"] == "ACTIVE"

    resumed_evts = norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-manage-1",
        "kind": "other",
        "title": "Run manage_task",
        "status": "completed",
        "rawInput": {"Action": "status", "TaskId": "task-1"},
    })
    assert any(e["step"]["index"] == hb1["step"]["index"] and e["step"]["state"] == "DONE" for e in resumed_evts)
    assert norm.has_active_scheduled_wait() is False

    # Wait cancelled immediately and standing IsDaemon=True cron must not hold the turn.
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-sched-cancel",
        "kind": "other",
        "title": "Run schedule",
        "status": "completed",
        "rawInput": {"DurationSeconds": 60},
        "rawOutput": "Wait cancelled (agent already has undelivered messages).",
    })
    assert norm.has_active_scheduled_wait() is False

    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-sched-daemon",
        "kind": "other",
        "title": "Run schedule",
        "status": "completed",
        "rawInput": {"CronExpression": "*/5 * * * *", "IsDaemon": True},
    })
    assert norm.has_active_scheduled_wait() is False

    # Active run_command with NotificationTimeoutSeconds tracks deadline until command finishes.
    now[0] = 200.0
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-cmd-1",
        "kind": "execute",
        "title": "run_command",
        "status": "in_progress",
        "rawInput": {"CommandLine": "pytest", "NotificationTimeoutSeconds": 300},
    })
    assert norm.next_wait_deadline() == 500.0
    assert norm.max_schedule_wait_duration() is None
    norm.normalize({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc-cmd-1",
        "status": "completed",
    })
    assert norm.next_wait_deadline() is None


def test_max_schedule_wait_duration_requires_explicit_args_and_disk_timer_tracks_duration(tmp_path):
    import json

    now = [100.0]
    norm = proto.SessionUpdateNormalizer(clock=lambda: now[0])

    # Un-explicit streaming `schedule` tool_call before rawInput arrives must NOT claim an explicit long duration.
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-sched-stream",
        "kind": "other",
        "title": "Run schedule",
        "status": "in_progress",
    })
    assert norm.has_active_scheduled_wait(now[0]) is True
    assert norm.max_schedule_wait_duration(now[0]) is None

    # Short explicit schedule <= 60s reports its exact duration; > 60s overrides with explicit duration.
    norm.normalize({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc-sched-stream",
        "status": "in_progress",
        "rawInput": {"DurationSeconds": "30"},
    })
    assert norm.max_schedule_wait_duration(now[0]) == 30.0

    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-sched-cron",
        "kind": "other",
        "title": "Run schedule",
        "status": "in_progress",
        "rawInput": {"CronExpression": "*/5 * * * *"},
    })
    assert norm.max_schedule_wait_duration(now[0]) == 1800.0

    # Disk timer entry records declared window into DiskActivitySnapshot.wait_duration_seconds.
    app_dir = tmp_path / "antigravity-cli"
    root = "sess-disk-dur"
    logs_dir = app_dir / "brain" / root / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    transcript = logs_dir / "transcript.jsonl"
    wall = [1_764_000_010.0]
    tracker = proto.DiskTaskActivityTracker(app_dir, root, wall_clock=lambda: wall[0])
    tracker.prepare()
    transcript.write_text(
        json.dumps({
            "step_index": 1,
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2025-11-24T17:46:40+00:00",
            "content": f"Tool is running as a background task with task id: {root}/task-1\nTask Description: Timer: 180s, Prompt: recheck",
        }) + "\n",
        encoding="utf-8",
    )
    snap = tracker.poll()
    assert snap.has_running_tasks is True
    assert snap.wait_duration_seconds == 180.0


def test_disk_task_activity_tracker_progress_and_timers(tmp_path):
    import json

    app_dir = tmp_path / "antigravity-cli"
    root = "sess-disk-1"
    child = "sess-child-1"
    tasks_dir = app_dir / "brain" / root / ".system_generated" / "tasks"
    logs_dir = app_dir / "brain" / root / ".system_generated" / "logs"
    child_logs = app_dir / "brain" / child / ".system_generated" / "logs"
    for d in (tasks_dir, logs_dir, child_logs):
        d.mkdir(parents=True)

    # Pre-existing turn task before prepare() must not trigger a hold.
    transcript = logs_dir / "transcript.jsonl"
    transcript.write_text(
        json.dumps({
            "step_index": 1,
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2026-11-29T00:00:00Z",
            "content": f"Tool is running as a background task with task id: {root}/task-1\nTask Description: old",
        }) + "\n",
        encoding="utf-8",
    )

    wall = [1_000_000.0]
    tracker = proto.DiskTaskActivityTracker(app_dir, root, wall_clock=lambda: wall[0])
    tracker.prepare()
    snap0 = tracker.poll()
    assert snap0.progressed is False
    assert snap0.has_running_tasks is False

    # Appending task log output reports disk progress.
    task_log = tasks_dir / "task-2.log"
    task_log.write_text("step 1...\n", encoding="utf-8")
    snap1 = tracker.poll()
    assert snap1.progressed is True

    # Appending a running Timer step in transcript exposes active wait remaining seconds.
    wall[0] = 1_764_000_010.0
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 2,
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2025-11-24T17:46:40+00:00",
            "content": f"Tool is running as a background task with task id: {root}/task-2\nTask Description: Timer: 300s, Prompt: recheck",
        }) + "\n")
    snap2 = tracker.poll()
    assert snap2.progressed is True
    assert snap2.has_running_tasks is True
    assert snap2.wait_remaining_seconds is not None and snap2.wait_remaining_seconds > 200.0

    # Timer firing clears active disk wait.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 3,
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "created_at": "2025-11-24T17:51:40+00:00",
            "content": f"sender={root}/task-2 priority=MESSAGE_PRIORITY_HIGH",
        }) + "\n")
    snap3 = tracker.poll()
    assert snap3.has_running_tasks is False
    assert snap3.wait_remaining_seconds is None

    # Invalid/traversal session IDs fail closed.
    bad = proto.DiskTaskActivityTracker(app_dir, "../escape")
    bad.prepare()
    assert bad.poll() == proto.DiskActivitySnapshot(progressed=False, has_running_tasks=False)


def test_wait_heartbeat_metadata_and_auto_close_on_tool_completion():
    now = [100.0]
    norm = proto.SessionUpdateNormalizer(clock=lambda: now[0])
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-long-1",
        "kind": "execute",
        "title": "run_command",
        "status": "in_progress",
        "rawInput": {"CommandLine": "npm run build", "NotificationTimeoutSeconds": 300},
    })
    wait_kind, rem = norm.scheduled_wait_info(110.0)
    assert wait_kind == "tool"
    assert rem is not None and abs(rem - 290.0) < 1e-6

    hb = norm.emit_wait_heartbeat("正在等待后台任务完成", wait_kind="task", wait_until=1410.0)
    assert hb["step"]["tool"] == "agy_wait"
    assert hb["step"]["state"] == "ACTIVE"
    assert hb["step"]["wait_kind"] == "task"
    assert hb["step"]["wait_until"] == 1410.0

    # Completing the blocking background tool closes agy_wait immediately so UI banners vanish.
    done_evts = norm.normalize({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc-long-1",
        "status": "completed",
    })
    assert any(
        evt["step"]["tool"] == "agy_wait" and evt["step"]["state"] == "DONE"
        for evt in done_evts
    )
    assert norm.close_wait_heartbeat() == []


def test_command_title_containing_schedule_or_subagent_does_not_arm_fake_wait():
    now = [100.0]
    norm = proto.SessionUpdateNormalizer(clock=lambda: now[0])

    # Shell command mentioning "schedule" and "invoke_subagent" in its CommandLine/title must not
    # be misclassified as a `schedule` timer or subagent launch.
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-pytest-sched",
        "kind": "execute",
        "title": 'python -m pytest -k "schedule or invoke_subagent or manage_task"',
        "status": "in_progress",
        "rawInput": {"CommandLine": 'python -m pytest -k "schedule or invoke_subagent or manage_task"'},
    })
    assert proto.is_background_outliving_tool(norm._tool_snapshots["tc-pytest-sched"]) is False
    assert norm.collect_subagent_tool_ids() == []

    norm.normalize({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc-pytest-sched",
        "status": "completed",
    })
    assert norm.has_active_scheduled_wait(now[0]) is False
    assert norm.has_outliving_background_work(now[0]) is False

    # Reading or editing a file named `schedule.py` must also not arm a timer wait.
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-edit-sched",
        "kind": "edit",
        "title": "Edit schedule.py",
        "status": "in_progress",
    })
    norm.normalize({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc-edit-sched",
        "status": "completed",
    })
    assert norm.has_active_scheduled_wait(now[0]) is False
    assert norm.has_outliving_background_work(now[0]) is False


def test_session_update_normalizer_tracks_average_ttft_across_calls_and_skips_waits():
    now = [10.0]
    norm = proto.SessionUpdateNormalizer(clock=lambda: now[0])

    # Call 1: prompt dispatched at t=10.0, first thought chunk at t=11.2 -> 1200ms
    norm.mark_llm_wait_start()
    now[0] = 11.2
    norm.normalize({
        "sessionUpdate": "agent_thought_chunk",
        "content": {"type": "text", "text": "thinking..."},
    })
    # Subsequent thought / message chunks in the same call must not add extra TTFT samples
    now[0] = 12.0
    norm.normalize({
        "sessionUpdate": "agent_message_chunk",
        "content": {"type": "text", "text": "calling tools"},
    })
    assert norm.ttft_samples_ms == [1200]
    assert norm.avg_ttft_ms == 1200

    # Parallel tools: wait starts only after the last active tool finishes
    now[0] = 12.1
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-1",
        "kind": "read",
        "title": "Read A",
        "status": "in_progress",
    })
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-2",
        "kind": "read",
        "title": "Read B",
        "status": "in_progress",
    })
    now[0] = 15.0
    norm.normalize({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc-1",
        "status": "completed",
    })
    now[0] = 16.0
    norm.normalize({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc-2",
        "status": "completed",
    })
    # Duplicate completion update for tc-2 must not shift the wait start timestamp
    now[0] = 16.4
    norm.normalize({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc-2",
        "status": "completed",
    })

    # Call 2: first chunk arrives at t=16.8 -> 800ms after tc-2 completed at 16.0
    now[0] = 16.8
    norm.normalize({
        "sessionUpdate": "agent_message_chunk",
        "content": {"type": "text", "text": "final answer"},
    })
    assert norm.ttft_samples_ms == [1200, 800]
    assert norm.avg_ttft_ms == 1000

    # Scheduled timer wait / heartbeat clears wait timer so idle sleep never pollutes TTFT
    now[0] = 20.0
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-sched",
        "kind": "other",
        "title": "schedule",
        "status": "in_progress",
        "rawInput": {"DurationSeconds": 60},
    })
    now[0] = 20.1
    norm.normalize({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc-sched",
        "status": "completed",
    })
    now[0] = 80.5
    norm.normalize({
        "sessionUpdate": "agent_message_chunk",
        "content": {"type": "text", "text": "woke up"},
    })
    assert norm.ttft_samples_ms == [1200, 800]
    assert norm.avg_ttft_ms == 1000


def test_prompt_outcome_watcher_cursor_export_and_from_cursor_recovery(tmp_path):
    import json
    import sqlite3

    app_data = tmp_path / "antigravity-cli"
    cid = "11111111-1111-1111-1111-111111111111"
    sub_cid = "22222222-2222-2222-2222-222222222222"

    (app_data / "conversations").mkdir(parents=True)
    conv_db = app_data / "conversations" / f"{cid}.db"
    c = sqlite3.connect(conv_db)
    c.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_payload BLOB)")
    c.execute("INSERT INTO steps VALUES (0, 15, ?)", (b"prior",))
    c.commit()

    sum_db = app_data / "conversation_summaries.db"
    sc = sqlite3.connect(sum_db)
    sc.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, parent_conversation_id TEXT)")
    sc.execute("INSERT INTO conversation_summaries VALUES (?, ?)", (sub_cid, cid))
    sc.commit()
    sc.close()

    parent_log = app_data / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    parent_log.parent.mkdir(parents=True)
    parent_log.write_text(
        json.dumps({"type": "PLANNER_RESPONSE", "step_index": 0, "model": "gemini-4-neon", "input_tokens": 999, "output_tokens": 99}) + "\n",
        encoding="utf-8",
    )

    sub_log = app_data / "brain" / sub_cid / ".system_generated" / "logs" / "transcript.jsonl"
    sub_log.parent.mkdir(parents=True)
    sub_log.write_text(
        json.dumps({"type": "PLANNER_RESPONSE", "step_index": 0, "model": "gemini-3.8-flash", "input_tokens": 888, "output_tokens": 88}) + "\n",
        encoding="utf-8",
    )

    watcher = proto.PromptOutcomeWatcher(app_data, cid)
    watcher.prepare()
    cursor = watcher.export_cursor()
    assert cursor["conversation_id"] == cid
    assert cursor["turn_start_index"] == 0
    assert cursor["transcript_offset"] == parent_log.stat().st_size
    assert cursor["descendant_offsets"][sub_cid] == sub_log.stat().st_size

    # Append post-restart/post-dispatch steps for the active turn only.
    c.execute("INSERT INTO steps VALUES (1, 15, ?)", (b"turn-step-1",))
    c.execute("INSERT INTO steps VALUES (2, 15, ?)", (b"turn-step-2",))
    c.commit()
    c.close()

    with parent_log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "PLANNER_RESPONSE", "step_index": 1, "model": "gemini-4-neon",
            "input_tokens": 100, "cache_read_tokens": 400, "output_tokens": 25, "thinking_tokens": 5,
        }) + "\n")
    with sub_log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "PLANNER_RESPONSE", "step_index": 1, "model": "gemini-3.8-flash",
            "input_tokens": 50, "cache_read_tokens": 150, "output_tokens": 15, "thinking_tokens": 0,
        }) + "\n")

    restored = proto.PromptOutcomeWatcher.from_cursor(app_data, cursor)
    assert restored is not None
    assert restored.turn_model_metrics() == (2, 0)
    p_steps = restored.turn_step_usages()
    s_steps = restored.turn_subagent_step_usages()
    assert len(p_steps) == 1 and p_steps[0]["input_tokens"] == 100 and p_steps[0]["cache_read_tokens"] == 400
    assert len(s_steps) == 1 and s_steps[0]["input_tokens"] == 50 and s_steps[0]["role"] == "subagent"

    # Reject invalid / traversal conversation IDs.
    assert proto.PromptOutcomeWatcher.from_cursor(app_data, {"conversation_id": "../escape"}) is None
    assert proto.PromptOutcomeWatcher.from_cursor(app_data, {"conversation_id": ""}) is None
    assert proto.PromptOutcomeWatcher.from_cursor(app_data, "not-a-dict") is None  # type: ignore[arg-type]


def test_prompt_outcome_watcher_incremental_partial_line_and_subagent_json_discovery(tmp_path):
    import json

    app_data = tmp_path / "app"
    cid = "11111111-1111-1111-1111-111111111111"
    sub_cid = "22222222-2222-2222-2222-222222222222"

    parent_log = app_data / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    parent_log.parent.mkdir(parents=True)
    # Single line without trailing newline: must be visible immediately and never double-counted later.
    line1 = json.dumps({
        "type": "PLANNER_RESPONSE",
        "step_index": 1,
        "model": "gemini-4-neon",
        "input_tokens": 100,
        "output_tokens": 20,
        "created_at": "2026-11-30T08:05:00+08:00",
    })
    parent_log.write_text(line1, encoding="utf-8")

    watcher = proto.PromptOutcomeWatcher(app_data, cid)
    # Simulate prepare before content was written (fresh turn)
    watcher._turn_transcript_offset = 0

    first = watcher.turn_step_usages()
    assert len(first) == 1
    assert first[0]["created_at"] == "2026-11-30T00:05:00+00:00"
    assert watcher.turn_step_usages() == first

    # Complete line 1 and append a half-written line 2 -> line 2 ignored without corrupting offset.
    line2 = json.dumps({
        "type": "PLANNER_RESPONSE",
        "step_index": 2,
        "model": "gemini-4-neon",
        "input_tokens": 250,
        "output_tokens": 40,
        "created_at": "2026-11-30T00:10:00Z",
    })
    half_idx = len(line2) // 2
    with parent_log.open("ab") as fh:
        fh.write(b"\n" + line2[:half_idx].encode("utf-8"))

    during_half = watcher.turn_step_usages()
    assert len(during_half) == 1
    assert during_half[0]["input_tokens"] == 100

    # Finish writing line 2 -> immediately visible!
    with parent_log.open("ab") as fh:
        fh.write(line2[half_idx:].encode("utf-8") + b"\n")

    completed = watcher.turn_step_usages()
    assert [s["step_index"] for s in completed] == [1, 2]
    assert completed[1]["input_tokens"] == 250
    assert completed[1]["created_at"] == "2026-11-30T00:10:00+00:00"

    # Steer / continue (reset_turn=False) preserves incremental caches.
    watcher.prepare(reset_turn=False)
    assert len(watcher.turn_step_usages()) == 2

    # Descendant discovery via brain/<cid>/.system_generated/subagents/<sub_cid>.json works without conversation_summaries.db.
    sub_meta = app_data / "brain" / cid / ".system_generated" / "subagents" / f"{sub_cid}.json"
    sub_meta.parent.mkdir(parents=True)
    sub_meta.write_text(json.dumps({"conversationId": sub_cid, "state": "SUBAGENT_STATE_RUNNING"}), encoding="utf-8")
    sub_log = app_data / "brain" / sub_cid / ".system_generated" / "logs" / "transcript.jsonl"
    sub_log.parent.mkdir(parents=True)
    sub_log.write_text(json.dumps({
        "type": "PLANNER_RESPONSE",
        "step_index": 1,
        "model": "gemini-3.8-flash",
        "input_tokens": 500,
        "output_tokens": 60,
        "created_at": "2026-11-30T00:16:00Z",
    }) + "\n", encoding="utf-8")

    assert proto.discover_descendant_conversations(app_data, cid) == [sub_cid]
    sub_steps = watcher.turn_subagent_step_usages()
    assert len(sub_steps) == 1
    assert sub_steps[0]["role"] == "subagent"
    assert sub_steps[0]["input_tokens"] == 500


def test_pending_reply_filters_sdk_reminders_and_restart_notices(tmp_path):
    import json

    app_dir = tmp_path / "antigravity-cli"
    root = "sess-pending-filter"
    logs_dir = app_dir / "brain" / root / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    transcript = logs_dir / "transcript.jsonl"

    # Reminder prompt without priority tag must not arm a false 120s pending reply.
    transcript.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "Reminder: work efficiently."}) + "\n",
        encoding="utf-8",
    )
    assert proto.has_pending_reply_on_disk(app_dir, root) is False

    # SYSTEM_SDK periodic notice must not arm pending reply.
    transcript.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "content": "[Message] sender=sub-1"}) + "\n",
        encoding="utf-8",
    )
    assert proto.has_pending_reply_on_disk(app_dir, root) is False

    # Server restart stopped notice must not arm pending reply.
    transcript.write_text(
        json.dumps({
            "type": "SYSTEM_MESSAGE",
            "content": "[Message] sender=system content=[Notice] All your subagents and background tasks have been stopped due to server restart.",
        }) + "\n",
        encoding="utf-8",
    )
    assert proto.has_pending_reply_on_disk(app_dir, root) is False

    # Real subagent wake message MUST return True.
    transcript.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "[Message] sender=child-1 done"}) + "\n",
        encoding="utf-8",
    )
    assert proto.has_pending_reply_on_disk(app_dir, root) is True


def test_detached_children_whitelist_reported_and_stop_step(tmp_path):
    import json

    app_dir = tmp_path / "antigravity-cli"
    root = "sess-root-wl"
    msg_dir = app_dir / "brain" / root / ".system_generated" / "messages"
    sub_dir = app_dir / "brain" / root / ".system_generated" / "subagents"
    msg_dir.mkdir(parents=True)
    sub_dir.mkdir(parents=True)

    children = [
        ("child-alive", "SUBAGENT_STATE_ALIVE", 10, "tc-alive"),
        ("child-running", "SUBAGENT_STATE_RUNNING", 15, "tc-running"),
        ("child-done", "SUBAGENT_STATE_DONE", 12, "tc-done"),
        ("child-stopped", "SUBAGENT_STATE_STOPPED", 12, "tc-stopped"),
        ("child-failed", "SUBAGENT_STATE_FAILED", 12, "tc-failed"),
        ("child-killed", "SUBAGENT_STATE_KILLED", 12, "tc-killed"),
    ]
    all_tids: list[str] = []
    for cid, state, spawn_step, tid in children:
        all_tids.append(tid)
        (sub_dir / f"{cid}.json").write_text(
            json.dumps({"conversationId": cid, "state": state, "spawnStepIndex": spawn_step}),
            encoding="utf-8",
        )
        c_msg = app_dir / "brain" / cid / ".system_generated" / "messages"
        c_msg.mkdir(parents=True)
        (c_msg / "launch.json").write_text(json.dumps({
            "sender": root,
            "sourceMetadata": {"tool": {"conversationId": root, "toolCall": {"id": tid, "name": "invoke_subagent"}}},
        }), encoding="utf-8")

    # Only ALIVE and RUNNING remain in work.
    assert sorted(proto.read_detached_children_at_work(app_dir, root, all_tids)) == ["tc-alive", "tc-running"]

    # Reporting in transcript excludes child-running; killing excludes child-alive.
    assert proto.read_detached_children_at_work(
        app_dir, root, all_tids, extra_reported_senders={"child-running"}
    ) == ["tc-alive"]
    assert proto.read_detached_children_at_work(
        app_dir, root, all_tids, killed_subagents={"child-alive"}
    ) == ["tc-running"]

    # Server restart / kill_all at step 12 stops step<=12 (child-alive) while preserving step>12 (child-running).
    assert proto.read_detached_children_at_work(
        app_dir, root, all_tids, stop_before_step=12
    ) == ["tc-running"]


def test_disk_tracker_daemons_kill_read_json_and_terminal_reply(tmp_path):
    import json

    app_dir = tmp_path / "antigravity-cli"
    root = "sess-tracker-hard"
    tasks_dir = app_dir / "brain" / root / ".system_generated" / "tasks"
    msg_dir = app_dir / "brain" / root / ".system_generated" / "messages"
    logs_dir = app_dir / "brain" / root / ".system_generated" / "logs"
    for d in (tasks_dir, msg_dir, logs_dir):
        d.mkdir(parents=True)

    transcript = logs_dir / "transcript.jsonl"
    wall = [1_764_000_000.0]
    tracker = proto.DiskTaskActivityTracker(app_dir, root, wall_clock=lambda: wall[0])
    tracker.prepare()

    # 1. IsDaemon=True run_command + daemon log growth -> not counted as running task and does not trigger progressed.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "\"vite --port 5173\"", "IsDaemon": "true"}}],
        }) + "\n")
        fh.write(json.dumps({
            "step_index": 2,
            "type": "GENERIC",
            "status": "RUNNING",
            "content": f"Tool is running as a background task with task id: {root}/task-1\nTask Description: vite --port 5173",
        }) + "\n")
        fh.write(json.dumps({
            "step_index": 3,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "content": "服务已在后台启动。",
        }) + "\n")

    snap1 = tracker.poll()
    assert snap1.has_running_tasks is False
    assert snap1.terminal_reply_observed is True

    # Appending to daemon task-1.log and writing read.json do NOT flip progressed to True.
    (tasks_dir / "task-1.log").write_text("server ready\n", encoding="utf-8")
    (msg_dir / "read.json").write_text(json.dumps({"m1": True}), encoding="utf-8")
    snap2 = tracker.poll()
    assert snap2.progressed is False
    assert snap2.terminal_reply_observed is True

    # 2. Trailing Reminder system message keeps terminal_reply_observed True.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"step_index": 4, "type": "SYSTEM_MESSAGE", "content": "Reminder: stay concise"}) + "\n")
    snap3 = tracker.poll()
    assert snap3.terminal_reply_observed is True

    # 3. Finite background command starts, then manage_task(Action="kill") clears it cleanly.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 5,
            "type": "GENERIC",
            "status": "RUNNING",
            "content": f"Tool is running as a background task with task id: {root}/task-2\nTask Description: npm test",
        }) + "\n")
    snap4 = tracker.poll()
    assert snap4.has_running_tasks is True
    assert snap4.terminal_reply_observed is False

    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 6,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "tool_calls": [{"name": "manage_task", "args": {"Action": "\"kill\"", "TaskId": f"\"{root}/task-2\""}}],
        }) + "\n")
    # While manage_task(kill) is requested in PLANNER_RESPONSE (e.g. awaiting approval), task-2 stays active.
    snap5_pending = tracker.poll()
    assert snap5_pending.has_running_tasks is True

    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 7,
            "type": "GENERIC",
            "status": "DONE",
            "content": f'Killed task "{root}/task-2".',
        }) + "\n")
    snap5 = tracker.poll()
    assert snap5.has_running_tasks is False

    # 4. Restart stopped broadcast clears pending tasks & records subagent_stop_step while bumping timer_clear_seq.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 8,
            "type": "GENERIC",
            "status": "RUNNING",
            "content": f"Tool is running as a background task with task id: {root}/task-3\nTask Description: Timer: 120s",
        }) + "\n")
    snap6 = tracker.poll()
    assert snap6.has_running_tasks is True
    prev_seq = snap6.timer_clear_seq

    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 9,
            "type": "SYSTEM_MESSAGE",
            "content": "[Message] sender=system priority=MESSAGE_PRIORITY_LOW content=[Notice] All your subagents and background tasks have been stopped due to server restart.",
        }) + "\n")
    snap7 = tracker.poll()
    assert snap7.has_running_tasks is False
    assert snap7.timer_clear_seq > prev_seq
    assert snap7.subagent_stop_step == 9


def test_collect_send_message_and_awakened_subagents_at_work(tmp_path):
    import json

    app_dir = tmp_path / "antigravity-cli"
    root = "11111111-1111-1111-1111-111111111111"
    child = "22222222-2222-2222-2222-222222222222"
    p_msg = app_dir / "brain" / root / ".system_generated" / "messages"
    p_sub = app_dir / "brain" / root / ".system_generated" / "subagents"
    p_logs = app_dir / "brain" / root / ".system_generated" / "logs"
    c_msg = app_dir / "brain" / child / ".system_generated" / "messages"
    for d in (p_msg, p_sub, p_logs, c_msg):
        d.mkdir(parents=True)

    # Prior turn: child spawned at step 5, already reported in parent inbox, and server restarted at step 8.
    (p_sub / f"{child}.json").write_text(
        json.dumps({"conversationId": child, "state": "SUBAGENT_STATE_ALIVE", "spawnStepIndex": 5}),
        encoding="utf-8",
    )
    (p_msg / "turn1_reply.json").write_text(json.dumps({"sender": child, "content": "turn1 done"}), encoding="utf-8")
    transcript = p_logs / "transcript.jsonl"
    transcript.write_text(
        json.dumps({
            "step_index": 8,
            "type": "SYSTEM_MESSAGE",
            "content": "[Message] sender=system priority=MESSAGE_PRIORITY_LOW content=[Notice] All your subagents and background tasks have been stopped due to server restart.",
        }) + "\n",
        encoding="utf-8",
    )
    assert proto.inspect_session_subagents_on_disk(app_dir, root) == (False, False)

    # New turn starts: normalizer sees send_message waking `child`.
    norm = proto.SessionUpdateNormalizer()
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-wake-1",
        "kind": "other",
        "title": "send_message",
        "status": "completed",
        "rawInput": {"Recipient": child, "Message": "do phase 2"},
    })
    send_tids, send_recips = norm.collect_send_message_calls()
    assert send_tids == ["tc-wake-1"]
    assert send_recips == {child}

    tracker = proto.DiskTaskActivityTracker(app_dir, root)
    tracker.prepare()
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 9,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "tool_calls": [{"name": "send_message", "args": {"Recipient": child, "Message": "do phase 2"}}],
        }) + "\n")
    snap1 = tracker.poll()
    assert child in snap1.awakened_subagents
    assert proto.read_awakened_subagents_at_work(
        app_dir,
        root,
        send_tool_call_ids=send_tids,
        send_recipients=send_recips,
        disk_awakened=snap1.awakened_subagents,
        turn_reported_senders=snap1.turn_reported_subagents,
        killed_subagents=snap1.killed_subagents,
    ) == [child]
    assert proto.inspect_session_subagents_on_disk(app_dir, root) == (True, True)

    # Child writes fresh inbox reply during this turn -> no longer working (now standby).
    (p_msg / "turn2_reply.json").write_text(json.dumps({"sender": child, "content": "phase 2 done"}), encoding="utf-8")
    snap2 = tracker.poll()
    assert child not in snap2.awakened_subagents
    assert child in snap2.turn_reported_subagents
    assert proto.read_awakened_subagents_at_work(
        app_dir,
        root,
        send_tool_call_ids=send_tids,
        send_recipients=send_recips,
        disk_awakened=snap2.awakened_subagents,
        turn_reported_senders=snap2.turn_reported_subagents,
        killed_subagents=snap2.killed_subagents,
    ) == []
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 10,
            "type": "SYSTEM_MESSAGE",
            "content": f"[Message] sender={child} priority=MESSAGE_PRIORITY_HIGH content=phase 2 done",
        }) + "\n")
    assert proto.inspect_session_subagents_on_disk(app_dir, root) == (True, False)

    # Second send_message in same turn supersedes the turn report.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 11,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "tool_calls": [{"name": "send_message", "args": {"Recipient": child, "Message": "phase 3"}}],
        }) + "\n")
    snap3 = tracker.poll()
    assert child in snap3.awakened_subagents
    assert child not in snap3.turn_reported_subagents
    assert proto.read_awakened_subagents_at_work(
        app_dir,
        root,
        send_tool_call_ids=send_tids,
        send_recipients=send_recips,
        disk_awakened=snap3.awakened_subagents,
        turn_reported_senders=snap3.turn_reported_subagents,
        killed_subagents=snap3.killed_subagents,
    ) == [child]


def test_summarize_session_subagents_detects_roles_and_waiting_for_user(tmp_path):
    import json
    import sqlite3

    app_dir = tmp_path / "antigravity-cli"
    root = "33333333-3333-3333-3333-333333333333"
    c_blocked_t = "44444444-4444-4444-4444-444444444444"
    c_blocked_db = "55555555-5555-5555-5555-555555555555"
    c_standby = "66666666-6666-6666-6666-666666666666"

    p_sub = app_dir / "brain" / root / ".system_generated" / "subagents"
    p_msg = app_dir / "brain" / root / ".system_generated" / "messages"
    convs = app_dir / "conversations"
    for d in (p_sub, p_msg, convs):
        d.mkdir(parents=True)

    (p_sub / f"{c_blocked_t}.json").write_text(
        json.dumps({
            "conversationId": c_blocked_t,
            "subagentDescriptor": {"typeName": "research", "role": "Auditor"},
            "state": "SUBAGENT_STATE_ALIVE",
            "spawnStepIndex": 1,
        }),
        encoding="utf-8",
    )
    (p_sub / f"{c_blocked_db}.json").write_text(
        json.dumps({
            "conversationId": c_blocked_db,
            "subagentDescriptor": {"typeName": "self", "role": "Runner"},
            "state": "SUBAGENT_STATE_RUNNING",
            "spawnStepIndex": 2,
        }),
        encoding="utf-8",
    )
    (p_sub / f"{c_standby}.json").write_text(
        json.dumps({
            "conversationId": c_standby,
            "subagentDescriptor": {"typeName": "research", "role": "Helper"},
            "state": "SUBAGENT_STATE_ALIVE",
            "spawnStepIndex": 3,
        }),
        encoding="utf-8",
    )
    (p_msg / "helper_done.json").write_text(json.dumps({"sender": c_standby, "content": "done"}), encoding="utf-8")

    # c_blocked_t stalls in transcript WAITING_FOR_USER.
    t_path = app_dir / "brain" / c_blocked_t / ".system_generated" / "logs" / "transcript.jsonl"
    t_path.parent.mkdir(parents=True, exist_ok=True)
    t_path.write_text(
        json.dumps({"step_index": 5, "type": "RUN_COMMAND", "status": "WAITING_FOR_USER"}) + "\n",
        encoding="utf-8",
    )

    # c_blocked_db stalls with status=6 in conversations/<cid>.db.
    conn = sqlite3.connect(convs / f"{c_blocked_db}.db")
    try:
        conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER, step_payload BLOB)")
        conn.execute("INSERT INTO steps (idx, step_type, status, step_payload) VALUES (1, 1, 6, X'')")
        conn.commit()
    finally:
        conn.close()

    summary = proto.summarize_session_subagents_on_disk(app_dir, root)
    assert summary.state == "blocked"
    assert summary.blocked_count == 2
    assert summary.standby_count == 1
    assert summary.working_count == 0
    by_id = {it.conversation_id: it for it in summary.items}
    assert by_id[c_blocked_t].role == "Auditor"
    assert by_id[c_blocked_t].state == "blocked"
    assert "RUN_COMMAND" in (by_id[c_blocked_t].blocked_reason or "")
    assert by_id[c_blocked_db].role == "Runner"
    assert by_id[c_blocked_db].state == "blocked"
    assert by_id[c_standby].role == "Helper"
    assert by_id[c_standby].state == "standby"






def test_subagent_permission_attribution_and_persistent_rule_builder(tmp_path):
    app_dir = tmp_path / "antigravity-cli"
    root_sid = "11111111-1111-1111-1111-111111111111"
    child_sid = "535ad909-1f69-46ab-8c96-0eaf54280a0d"
    sub_dir = app_dir / "brain" / root_sid / ".system_generated" / "subagents"
    sub_dir.mkdir(parents=True)
    (sub_dir / f"{child_sid}.json").write_text(
        '{"conversationId": "' + child_sid + '", "subagentDescriptor": {"role": "PermTester", "typeName": "self"}}',
        encoding="utf-8",
    )

    params = {
        "sessionId": root_sid,
        "toolCall": {
            "toolCallId": f"{child_sid}:call_2179451098155160267",
            "kind": "execute",
            "title": "python -m pytest tests/test_anti_acp.py",
            "rawInput": {"CommandLine": "python -m pytest tests/test_anti_acp.py"},
        },
        # Upstream subagent requests only carry allow_once + reject_once
        "options": [
            {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
            {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
        ],
    }
    prompt = proto.extract_permission_prompt(
        params,
        app_data_dir=app_dir,
        root_session_id=root_sid,
        workspace=tmp_path,
    )
    assert prompt["source_subagent_id"] == child_sid
    assert prompt["source_subagent_label"] == "PermTester"
    assert prompt["allow_always"] is True
    assert prompt["persistable_rule"] == "command(python -m pytest)"

    # Dangerous / shell-wrapper / chained commands must NOT produce a persistent rule
    for unsafe_cmd in (
        "powershell -Command 'echo hi'",
        "git status && rm -rf /",
        "python -c 'print(1)'",
        "rm -rf dist",
    ):
        unsafe = proto.build_persistent_permission_rule(
            {"prompt_type": "approval", "tool_kind": "execute", "command": unsafe_cmd},
            workspace=tmp_path,
        )
        assert unsafe is None, f"unexpected persistent rule for {unsafe_cmd}: {unsafe}"

    # Safe narrow commands produce clean rules
    assert (
        proto.build_persistent_permission_rule(
            {"prompt_type": "approval", "tool_kind": "execute", "command": "git status --short"},
            workspace=tmp_path,
        )
        == "command(git status)"
    )


def test_approval_broker_concurrent_fifo_queue_no_overwrite():
    broker = proto.ApprovalBroker()
    p1 = broker.enqueue({"title": "Cmd 1", "details": "git status", "prompt_type": "approval", "tool_kind": "execute", "allow_always": True})
    p2 = broker.enqueue({"title": "Cmd 2", "details": "pytest", "prompt_type": "approval", "tool_kind": "execute", "allow_always": True, "source_subagent_label": "WorkerA"})

    views = broker.list_views()
    assert [v["id"] for v in views] == [p1.id, p2.id]
    assert views[1]["source_subagent_label"] == "WorkerA"
    assert broker.first_view()["id"] == p1.id
    assert broker.count() == 2

    # Deciding p2 out-of-order wakes ONLY p2 and keeps p1 intact
    assert broker.decide(p2.id, "allow_always", persist=True) is True
    assert p2.event.is_set() and p2.decision == "allow_always" and p2.persist is True
    assert not p1.event.is_set()
    assert [v["id"] for v in broker.list_views()] == [p1.id]

    # Deciding p1 drains queue cleanly
    assert broker.decide(p1.id, "allow") is True
    assert p1.event.is_set() and p1.decision == "allow"
    assert broker.has_pending() is False


def test_phase2_recursive_grandchild_blocked_and_active_progress_transcript(tmp_path):
    import json
    from server.services import agy_subagent_tracker as tracker_mod

    app_dir = tmp_path / "app"
    root_sid = "11111111-1111-1111-1111-111111111111"
    child_a = "22222222-2222-2222-2222-222222222222"
    grandchild_g = "33333333-3333-3333-3333-333333333333"
    child_b = "44444444-4444-4444-4444-444444444444"

    # Root spawned child_a and child_b; both sent an early progress message to root.
    root_sub = app_dir / "brain" / root_sid / ".system_generated" / "subagents"
    root_sub.mkdir(parents=True, exist_ok=True)
    (root_sub / f"{child_a}.json").write_text(
        json.dumps({"conversationId": child_a, "state": "SUBAGENT_STATE_ALIVE", "spawnStepIndex": 1, "subagentDescriptor": {"role": "Lead"}}),
        encoding="utf-8",
    )
    (root_sub / f"{child_b}.json").write_text(
        json.dumps({"conversationId": child_b, "state": "SUBAGENT_STATE_ALIVE", "spawnStepIndex": 2, "subagentDescriptor": {"role": "Runner"}}),
        encoding="utf-8",
    )
    root_logs = app_dir / "brain" / root_sid / ".system_generated" / "logs"
    root_logs.mkdir(parents=True, exist_ok=True)
    (root_logs / "transcript.jsonl").write_text(
        json.dumps({"step_index": 5, "type": "USER_INPUT", "user_input": f"<MESSAGE sender=\"{child_a}\">started</MESSAGE>"}) + "\n"
        + json.dumps({"step_index": 6, "type": "USER_INPUT", "user_input": f"<MESSAGE sender=\"{child_b}\">progress</MESSAGE>"}) + "\n",
        encoding="utf-8",
    )

    # child_a spawned grandchild_g which is WAITING_FOR_USER.
    a_sub = app_dir / "brain" / child_a / ".system_generated" / "subagents"
    a_sub.mkdir(parents=True, exist_ok=True)
    (a_sub / f"{grandchild_g}.json").write_text(
        json.dumps({"conversationId": grandchild_g, "state": "SUBAGENT_STATE_ALIVE", "spawnStepIndex": 1, "subagentDescriptor": {"role": "DeepWorker"}}),
        encoding="utf-8",
    )
    g_logs = app_dir / "brain" / grandchild_g / ".system_generated" / "logs"
    g_logs.mkdir(parents=True, exist_ok=True)
    (g_logs / "transcript.jsonl").write_text(
        json.dumps({"step_index": 1, "type": "RUN_COMMAND", "status": "WAITING_FOR_USER"}) + "\n",
        encoding="utf-8",
    )

    # child_b sent progress to root earlier, but its own transcript tail is still RUNNING.
    b_logs = app_dir / "brain" / child_b / ".system_generated" / "logs"
    b_logs.mkdir(parents=True, exist_ok=True)
    (b_logs / "transcript.jsonl").write_text(
        json.dumps({"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command"}]}) + "\n",
        encoding="utf-8",
    )

    summary = tracker_mod.summarize_descendant_subagents_on_disk(app_dir, root_sid)
    assert summary.state == "blocked"
    assert summary.blocked_count == 1
    assert summary.working_count >= 1
    assert summary.has_busy is True
    assert "DeepWorker" in [it.role for it in summary.items if it.state == "blocked"]
    assert "Runner" in [it.role for it in summary.items if it.state == "working"]
    deep_item = next(it for it in summary.items if it.role == "DeepWorker")
    assert deep_item.depth == 2
    assert deep_item.parent_conversation_id == child_a
    assert deep_item.latest_activity
    runner_item = next(it for it in summary.items if it.role == "Runner")
    assert runner_item.depth == 1
    assert runner_item.parent_conversation_id is None
    assert runner_item.latest_activity == "执行命令"


def test_update_steps_and_focus_emits_deduped_steps_update_without_tool_noise():
    norm = proto.SessionUpdateNormalizer()

    # Exact live wire format observed from agy 1.5.20 acp (paired tool_call + tool_call_update)
    ev1 = norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "call_steps_1",
        "name": "update_steps",
        "title": "Run update_steps",
        "status": "in_progress",
        "kind": "other",
        "rawInput": {
            "steps": [
                {"title": "Inspect protocol", "status": "in_progress"},
                {"title": "Wire checklist UI", "status": "pending"},
            ]
        },
    })
    assert len(ev1) == 1
    assert ev1[0]["type"] == "steps.update"
    assert ev1[0]["steps"] == [
        {"title": "Inspect protocol", "status": "in_progress"},
        {"title": "Wire checklist UI", "status": "pending"},
    ]

    # Duplicate completed frame must NOT re-emit or leak a tool_call bubble
    ev2 = norm.normalize({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "call_steps_1",
        "name": "update_steps",
        "title": "Run update_steps",
        "status": "completed",
        "kind": "other",
        "rawInput": {
            "steps": [
                {"title": "Inspect protocol", "status": "in_progress"},
                {"title": "Wire checklist UI", "status": "pending"},
            ]
        },
    })
    assert ev2 == []

    # update_focus emits steps.update carrying existing steps + updated focus
    ev3 = norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "call_focus_1",
        "name": "update_focus",
        "title": "Run update_focus",
        "status": "in_progress",
        "rawInput": {"focus": "Checking protocol frames"},
    })
    assert len(ev3) == 1
    assert ev3[0]["type"] == "steps.update"
    assert ev3[0]["focus"] == "Checking protocol frames"
    assert len(ev3[0]["steps"]) == 2

    # Standard ACP `plan` entries also map onto the same steps.update model
    ev4 = norm.normalize({
        "sessionUpdate": "plan",
        "entries": [
            {"content": "Inspect protocol", "status": "completed"},
            {"content": "Wire checklist UI", "status": "completed"},
        ],
    })
    assert len(ev4) == 1
    assert ev4[0]["type"] == "steps.update"
    assert ev4[0]["steps"] == [
        {"title": "Inspect protocol", "status": "done"},
        {"title": "Wire checklist UI", "status": "done"},
    ]


def test_usage_update_emits_deduped_context_update():
    norm = proto.SessionUpdateNormalizer()
    e1 = norm.normalize({"sessionUpdate": "usage_update", "used": 180000, "size": 1048576})
    assert e1 == [{"seq": 1, "type": "context.update", "used": 180000, "size": 1048576}]
    assert norm.context_used == 180000
    assert norm.context_size == 1048576
    # Identical update is deduplicated
    assert norm.normalize({"sessionUpdate": "usage_update", "used": 180000, "size": 1048576}) == []
    # Updated value emits a new context.update
    e2 = norm.normalize({"sessionUpdate": "usage_update", "used": 250000, "size": 1048576})
    assert e2 == [{"seq": 2, "type": "context.update", "used": 250000, "size": 1048576}]


def test_session_info_update_emits_deduped_session_title():
    norm = proto.SessionUpdateNormalizer()
    e1 = norm.normalize({"sessionUpdate": "session_info_update", "title": "  Analyze   Auth Refresh Flow \n"})
    assert e1 == [{"seq": 0, "type": "session.title", "title": "Analyze Auth Refresh Flow"}]
    assert norm.session_title == "Analyze Auth Refresh Flow"
    # Duplicate title is deduplicated
    assert norm.normalize({"sessionUpdate": "session_info_update", "title": "Analyze Auth Refresh Flow"}) == []
    # Blank title is ignored
    assert norm.normalize({"sessionUpdate": "session_info_update", "title": "   "}) == []
    # Updated title emits a fresh session.title event
    e2 = norm.normalize({"sessionUpdate": "session_info_update", "title": "Fix Token Refresh Race"})
    assert e2 == [{"seq": 0, "type": "session.title", "title": "Fix Token Refresh Race"}]


def test_current_mode_update_maps_and_dedupes_session_mode():
    norm = proto.SessionUpdateNormalizer()
    assert proto.map_acp_mode_to_hub_mode("plan") == "plan"
    assert proto.map_acp_mode_to_hub_mode("accept-edits") == "accept-edits"
    assert proto.map_acp_mode_to_hub_mode("default") == "accept-edits"
    assert proto.map_acp_mode_to_hub_mode("unknown-experimental") is None

    e1 = norm.normalize({"sessionUpdate": "current_mode_update", "currentModeId": "plan"})
    assert e1 == [{"seq": 0, "type": "session.mode", "mode": "plan", "raw_mode_id": "plan"}]
    assert norm.current_mode_id == "plan"
    # Duplicate mapped mode is deduplicated
    assert norm.normalize({"sessionUpdate": "current_mode_update", "currentModeId": "plan"}) == []
    # Switching back to edit emits accept-edits
    e2 = norm.normalize({"sessionUpdate": "current_mode_update", "currentModeId": "accept-edits"})
    assert e2 == [{"seq": 0, "type": "session.mode", "mode": "accept-edits", "raw_mode_id": "accept-edits"}]
    # Unrecognized mode id is recorded on current_mode_id but emits no spurious hub event
    assert norm.normalize({"sessionUpdate": "current_mode_update", "currentModeId": "custom_x"}) == []
    assert norm.current_mode_id == "custom_x"


def test_audit_p0_error_classifiers_avoid_substring_false_positives():
    # Word-boundary rate-limit classifier must ignore ordinary words containing "rate".
    assert proto.is_rate_limit_error_text("Failed to generate response") is False
    assert proto.is_rate_limit_error_text("Unable to operate on separate files") is False
    assert proto.is_rate_limit_error_text("Please iterate and moderate output") is False
    assert proto.is_rate_limit_error_text("HTTP 429 Too Many Requests: rate limit exceeded") is True
    assert proto.is_rate_limit_error_text("RESOURCE_EXHAUSTED: quota exceeded") is True

    # Auth classifier must ignore "author" / "authority".
    assert proto.is_auth_error_text("Unknown git author email") is False
    assert proto.is_auth_error_text("Certificate authority mismatch") is False
    assert proto.is_auth_error_text("UNAUTHENTICATED: please sign in again") is True
    assert proto.is_auth_error_text("login required for this account") is True


def test_audit_p0_subagent_question_recognition_and_no_default_option_fallback():
    child_cid = "11111111-2222-3333-4444-555555555555"
    params = {
        "toolCall": {
            "toolCallId": f"{child_cid}:interaction_q1",
            "kind": "other",
            "title": "Fallback title",
            "rawInput": {"question": "请选择部署环境"},
        },
        "options": [
            {"optionId": "opt_stage", "name": "Staging", "description": "测试预发环境"},
            {"optionId": "opt_prod", "name": "Production", "description": "正式生产环境"},
        ],
    }
    assert proto.is_user_input_request(params) is True
    assert proto.parse_subagent_source_id(params["toolCall"]["toolCallId"]) == child_cid
    # Questions must ALWAYS ask even under full-access mode.
    assert proto.evaluate_permission("accept-edits", "full-access", params, proto.RuntimeGrants(), None) == "ask"
    prompt = proto.extract_permission_prompt(params)
    assert prompt["prompt_type"] == "question"
    assert prompt["default_option"] is None
    assert prompt["question"]["question"] == "请选择部署环境"
    assert prompt["question"]["options"] == [
        {"id": "opt_stage", "label": "Staging", "description": "测试预发环境"},
        {"id": "opt_prod", "label": "Production", "description": "正式生产环境"},
    ]


def test_audit_p0_prompt_outcome_watcher_handoff_cursor_prevents_double_billing(tmp_path):
    import json

    app_dir = tmp_path / "antigravity-cli"
    conv_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    log_path = app_dir / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    log_path.parent.mkdir(parents=True)
    log_path.write_text("", encoding="utf-8")

    watcher1 = proto.PromptOutcomeWatcher(app_dir, conv_id)
    watcher1.prepare()

    # Turn 1 writes one usage entry.
    turn1_line = json.dumps({
        "type": "PLANNER_RESPONSE",
        "step_index": 1,
        "model": "gemini-4-neon-high",
        "input_tokens": 1000,
        "output_tokens": 200,
    }) + "\n"
    log_path.write_text(turn1_line, encoding="utf-8")
    t1_steps = watcher1.turn_step_usages()
    assert len(t1_steps) == 1
    assert t1_steps[0]["input_tokens"] == 1000

    # Export handoff cursor for continuation turn; turn 2 must NOT re-bill turn 1.
    handoff = watcher1.export_handoff_cursor()
    assert handoff["transcript_offset"] == log_path.stat().st_size
    watcher2 = proto.PromptOutcomeWatcher.from_cursor(app_dir, handoff)
    assert watcher2 is not None
    assert watcher2.turn_step_usages() == []

    # Turn 2 appends a new usage line; only turn 2's incremental step is billed.
    turn2_line = json.dumps({
        "type": "PLANNER_RESPONSE",
        "step_index": 2,
        "model": "gemini-4-neon-high",
        "input_tokens": 500,
        "output_tokens": 100,
    }) + "\n"
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(turn2_line)
    t2_steps = watcher2.turn_step_usages()
    assert len(t2_steps) == 1
    assert t2_steps[0]["input_tokens"] == 500


def test_audit_p1_protocol_normalizer_edit_diff_compaction_checklist_clear_and_mimes(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "demo.py"
    target.write_text("x = 1\ny = 2\n", encoding="utf-8")

    # 1. edit_file (old_string/new_string) & write_file diff generation with workspace-relative path
    norm = proto.SessionUpdateNormalizer(proto.make_pre_edit_reader(ws))
    ev_edit = norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "e1",
        "kind": "edit",
        "title": "edit_file",
        "status": "in_progress",
        "rawInput": {"file_path": "demo.py", "old_string": "y = 2", "new_string": "y = 42"},
    })
    assert "+y = 42" in (ev_edit[0]["step"].get("diff") or "")

    # 2. Compaction updates produce visible compact step events
    ev_cmp1 = norm.normalize({"sessionUpdate": "compaction_update", "status": "in_progress", "detail": "压缩历史对话"})
    ev_cmp2 = norm.normalize({"sessionUpdate": "compaction_summary_chunk", "content": {"type": "text", "text": "已保留关键结论"}})
    ev_cmp3 = norm.normalize({"sessionUpdate": "compaction_update", "status": "completed"})
    assert ev_cmp1[0]["step"]["tool"] == "compact" and ev_cmp1[0]["step"]["state"] == "ACTIVE"
    assert "已保留关键结论" in (ev_cmp2[0]["step"].get("output") or "")
    assert ev_cmp3[0]["step"]["state"] == "DONE"

    # 3. Checklist supports "running update_steps", follow-up untitled tool_call_update, and explicit empty clear
    ev_cl1 = norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "cl-1",
        "title": "Running update_steps",
        "status": "in_progress",
        "rawInput": {},
    })
    assert ev_cl1 == []
    ev_cl2 = norm.normalize({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "cl-1",
        "status": "completed",
        "rawInput": {"steps": [{"title": "Step A", "status": "in_progress"}]},
    })
    assert ev_cl2 and ev_cl2[0]["type"] == "steps.update" and len(ev_cl2[0]["steps"]) == 1
    ev_cl3 = norm.normalize({"sessionUpdate": "plan_removed"})
    assert ev_cl3 and ev_cl3[0]["type"] == "steps.update" and ev_cl3[0]["steps"] == []

    # 4. MIME extension table prevents Windows .ts -> video/mp2t and handles .webp/.m4a
    ts_file = ws / "app.ts"
    ts_file.write_text("export const a = 1\n", encoding="utf-8")
    webp_file = ws / "pic.webp"
    webp_file.write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
    m4a_file = ws / "clip.m4a"
    m4a_file.write_bytes(b"\x00\x00\x00\x18ftypM4A ")
    blocks = proto.build_prompt_blocks(
        "check files",
        [],
        [
            {"path": str(ts_file), "name": "app.ts"},
            {"path": str(webp_file), "name": "pic.webp"},
            {"path": str(m4a_file), "name": "clip.m4a"},
        ],
        {"image": True, "audio": True, "embeddedContext": True},
    )
    res_block = next(b for b in blocks if b["type"] == "resource")
    img_block = next(b for b in blocks if b["type"] == "image")
    aud_block = next(b for b in blocks if b["type"] == "audio")
    assert res_block["resource"]["mimeType"] == "text/typescript"
    assert img_block["mimeType"] == "image/webp"
    assert aud_block["mimeType"] == "audio/mp4"


def test_readonly_command_classifier_and_builtin_read_tools(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    grants = proto.RuntimeGrants()

    safe_cmds = [
        'rg -n "EXECUTION_POLICIES|auto-accept-edits" server/ webui/src/',
        "git status -sb",
        "git log -n 10 --oneline",
        "git -C subrepo diff --stat",
        "git show HEAD --stat",
        "git branch -a",
        "git branch --show-current",
        "git tag -l",
        "git remote -v",
        "git stash list",
        "git config --get user.name",
        "Get-ChildItem docs/plans -Name",
        "Get-Content server/routes/anti.py -TotalCount 40",
        'Select-String -Path server/*.py -Pattern "foo"',
        "ls -la",
        "dir",
        "cat README.md",
        "git log --oneline -n 20 | head -n 10",
    ]
    for cmd in safe_cmds:
        assert proto.is_safe_readonly_command(cmd) is True, f"expected safe: {cmd}"
        req = {"toolCall": {"toolCallId": "c1", "kind": "execute", "rawInput": {"CommandLine": cmd}}}
        # Allowed automatically in auto-accept-edits and plan modes
        assert proto.evaluate_permission("accept-edits", "auto-accept-edits", req, grants, workspace) == "allow"
        assert proto.evaluate_permission("plan", "approval-required", req, grants, workspace) == "allow"
        # Still prompts when user explicitly chose Edit · approval-required
        assert proto.evaluate_permission("accept-edits", "approval-required", req, grants, workspace) == "ask"

    unsafe_cmds = [
        "pytest -q",
        "npm test -- --run",
        'python -c "print(1)"',
        'pwsh -c "Get-ChildItem"',
        "git status; rm -rf /",
        "git status && rm -rf /",
        "git status || calc",
        "cat a.txt > b.txt",
        'rg "$(whoami)" server/',
        'rg "`whoami`" server/',
        "rg --pre=sh foo server/",
        "fd -x rm {} .",
        "find . -delete",
        "find . -exec rm {} +",
        "sort -o out.txt in.txt",
        "git -c core.pager=calc log",
        "git diff --output=out.patch",
        "git branch -D feature",
        "git branch new-branch",
        "git checkout main",
        "git reset --hard",
        "git push origin main",
        "Select-Object @{N='x';E={calc}}",
        "git log | xargs rm",
        "cat a.txt | sh",
    ]
    for cmd in unsafe_cmds:
        assert proto.is_safe_readonly_command(cmd) is False, f"expected unsafe: {cmd}"
        req = {"toolCall": {"toolCallId": "c2", "kind": "execute", "rawInput": {"CommandLine": cmd}}}
        # Plan mode stays strictly read-only: catastrophic commands are hard-denied, other unsafe commands prompt.
        expected = "deny" if proto.is_catastrophic_command(cmd) else "ask"
        assert proto.evaluate_permission("plan", "approval-required", req, grants, workspace) == expected

    # Builtin read tool tagged kind="other" is allowed in Plan mode; MCP tool tagged kind="other" still asks in Plan.
    builtin_read_other = {
        "toolCall": {"toolCallId": "r1", "kind": "other", "title": "read_file", "rawInput": {"ToolName": "read_file", "Path": "a.py"}}
    }
    mcp_other = {
        "toolCall": {"toolCallId": "m1", "kind": "other", "title": "read_file", "_meta": {"is_mcp_tool_call": True}, "rawInput": {}}
    }
    assert proto.evaluate_permission("plan", "approval-required", builtin_read_other, grants, workspace) == "allow"
    assert proto.evaluate_permission("plan", "approval-required", mcp_other, grants, workspace) == "ask"
    assert proto.evaluate_permission("accept-edits", "auto-accept-edits", builtin_read_other, grants, workspace) == "allow"
    assert proto.evaluate_permission("accept-edits", "auto-accept-edits", mcp_other, grants, workspace) == "allow"


def test_auto_mode_destructive_only_blacklist(tmp_path):
    """Auto mode (auto-accept-edits) allows routine work and only intercepts destructive operations."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    grants = proto.RuntimeGrants()

    allowed_cmds = [
        "pytest -q",
        "npm test -- --run",
        "npm run lint && npm run build",
        "python scripts/build_all.py",
        'git add . && git commit -m "document rm -rf guard"',
        'rg -n "rm -rf|DROP TABLE" server/',
        "git checkout -b feat/policy",
        "git push origin feat/policy",
        "git clean -n",
        "git clean --dry-run -fd",
        "git restore --staged app.py",
        "curl -sS https://example.com",
        "cat a.txt > out.txt",
        'python -c "print(1 + 2)"',
        "rsync -av src/ dst/",
        "robocopy src dst /E",
        'git commit -m "delete old rimraf helper"',
        'rg "robocopy /MIR" docs/',
    ]
    for cmd in allowed_cmds:
        assert proto.is_destructive_command(cmd) is False, f"unexpectedly flagged destructive: {cmd}"
        assert proto.is_catastrophic_command(cmd) is False, f"unexpectedly flagged catastrophic: {cmd}"
        req = {"toolCall": {"toolCallId": "ok", "kind": "execute", "rawInput": {"CommandLine": cmd}}}
        assert proto.evaluate_permission("accept-edits", "auto-accept-edits", req, grants, workspace) == "allow", cmd

    destructive_cmds = [
        "",
        "rm -rf dist",
        "rm -rf /home/alice/project/dist",
        r"Remove-Item -Recurse -Force C:\Users\alice\repo\temp",
        "rm -rf /var/tmp/build",
        "rmdir /s /q build",
        "del /q foo.py",
        "rimraf dist",
        "sdelete -p 1 secret.bin",
        "del-item temp.log",
        "Remove-Item -Recurse -Force build/a",
        "ri ./cache",
        "Clear-Content app.log",
        "shred secret.key",
        'pwsh -Command "Remove-Item foo.txt"',
        'bash -c "rm -f bar.txt"',
        'cmd /c "del foo.txt"',
        "git status && rm -rf build",
        "git status; rm -rf /tmp/demo",
        "git ls-files | xargs rm",
        "find . -delete",
        "find . -exec rm {} +",
        "fd -x rm {} .",
        'echo $(rm -rf tmp)',
        'python -c "import shutil; shutil.rmtree(\'x\')"',
        'node -e "require(\'fs\').rmSync(\'x\', { recursive: true })"',
        'pwsh -c "[System.IO.File]::Delete(\'a.txt\')"',
        "git rm app.py",
        "git reset --hard HEAD~1",
        "git clean -fdx",
        "git push --force origin main",
        "git push -f",
        "git push origin --delete old-branch",
        "git push origin :old-branch",
        "git branch -D feature",
        "git tag -d v1.0",
        "git stash drop",
        "git stash clear",
        "git checkout -- .",
        "git restore app.py",
        "git filter-repo --path secrets.txt",
        "rsync -av --delete src/ dst/",
        "rsync -a --delete-excluded src/ dst/",
        "robocopy src dst /MIR",
        "robocopy src dst /PURGE",
        "diskpart",
        "dd if=in.bin of=out.bin bs=1M",
        "shutdown /s /t 0",
        r"reg delete HKCU\Software\Foo /f",
        'sqlite3 app.db "DROP TABLE runs"',
        'psql -c "TRUNCATE TABLE users"',
        'psql -c "DROP COLLECTION events"',
        'mongosh --eval "db.users.drop()"',
        "docker system prune -f",
        "docker rm -f web",
        "kubectl delete pod api",
    ]
    for cmd in destructive_cmds:
        if cmd:
            assert proto.is_destructive_command(cmd) is True, f"expected destructive: {cmd}"
            assert proto.is_catastrophic_command(cmd) is False, f"expected ask not deny: {cmd}"
        req = {"toolCall": {"toolCallId": "bad", "kind": "execute", "rawInput": {"CommandLine": cmd}}}
        assert proto.evaluate_permission("accept-edits", "auto-accept-edits", req, grants, workspace) == "ask", cmd
        assert proto.evaluate_permission("accept-edits", "full-access", req, grants, workspace) == "allow", cmd

    # Non-command tool kinds in Auto vs Turbo
    move_req = {"toolCall": {"toolCallId": "mv1", "kind": "move", "locations": [{"path": str(workspace / "a.py")}]}}
    delete_req = {"toolCall": {"toolCallId": "del1", "kind": "delete", "locations": [{"path": str(workspace / "a.py")}]}}
    mcp_safe = {"toolCall": {"toolCallId": "m_ok", "kind": "other", "title": "search_docs", "_meta": {"is_mcp_tool_call": True}, "rawInput": {}}}
    mcp_delete = {"toolCall": {"toolCallId": "m_del", "kind": "other", "title": "delete_record", "_meta": {"is_mcp_tool_call": True}, "rawInput": {}}}
    ask_user_req = {"toolCall": {"toolCallId": "ask1", "kind": "other", "title": "ask_user", "rawInput": {"ToolName": "ask_user"}}}

    assert proto.evaluate_permission("accept-edits", "auto-accept-edits", move_req, grants, workspace) == "allow"
    assert proto.evaluate_permission("accept-edits", "auto-accept-edits", delete_req, grants, workspace) == "ask"
    assert proto.evaluate_permission("accept-edits", "full-access", delete_req, grants, workspace) == "allow"
    assert proto.evaluate_permission("accept-edits", "auto-accept-edits", mcp_safe, grants, workspace) == "allow"
    assert proto.evaluate_permission("accept-edits", "auto-accept-edits", mcp_delete, grants, workspace) == "ask"
    assert proto.evaluate_permission("accept-edits", "full-access", mcp_delete, grants, workspace) == "allow"
    assert proto.evaluate_permission("accept-edits", "auto-accept-edits", ask_user_req, grants, workspace) == "ask"
    assert proto.evaluate_permission("accept-edits", "full-access", ask_user_req, grants, workspace) == "ask"


def test_catastrophic_commands_hard_denied_even_with_session_grants(tmp_path):
    """Catastrophic OS/drive/home/disk/registry wipes are hard-denied in Auto mode, even with session grants."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    grants = proto.RuntimeGrants()
    grants.record("execute")
    grants.record("delete")

    catastrophic_cmds = [
        r"rm -rf C:\\",
        r"del /f /s /q D:\\",
        "rm -rf /",
        "rm -rf /*",
        "rm -rf /c/",
        "rm -rf /mnt/c/",
        "rm -rf /etc",
        "rm -rf /usr/local",
        "rm -rf /System",
        "rm -rf /var/*",
        r"Remove-Item -Recurse -Force C:\Windows",
        r'Remove-Item -Path "C:\Program Files\*" -Recurse -Force',
        r"Remove-Item -LiteralPath C:\ProgramData -Recurse",
        "rm -rf ~",
        "rm -rf ~/*",
        "rm -rf $HOME",
        'rm -rf "${HOME}"',
        "Remove-Item -Recurse -Force $env:USERPROFILE",
        "del /f /s /q %USERPROFILE%",
        "rm -rf /home/alice",
        "rm -rf /Users/alice/*",
        r"rm -rf C:\Users\alice",
        r"Remove-Item -Recurse C:\Users",
        'bash -c "rm -rf /"',
        'pwsh -Command "Remove-Item -Recurse -Force C:\\Windows"',
        "format C:",
        "echo clean | diskpart",
        "mkfs.ext4 /dev/sda1",
        "wipefs -a /dev/sdb",
        "dd if=/dev/zero of=/dev/sda bs=1M",
        r"dd if=/dev/zero of=\\.\PhysicalDrive0",
        r"reg delete HKLM\Software\Microsoft /f",
        r"reg delete HKEY_LOCAL_MACHINE\SYSTEM /f",
        r"reg delete HKEY_CLASSES_ROOT\exefile /f",
    ]
    for cmd in catastrophic_cmds:
        assert proto.is_catastrophic_command(cmd) is True, f"expected catastrophic: {cmd}"
        req = {"toolCall": {"toolCallId": "cat1", "kind": "execute", "rawInput": {"CommandLine": cmd}}}
        assert proto.evaluate_permission("accept-edits", "auto-accept-edits", req, grants, workspace) == "deny", cmd
        assert proto.evaluate_permission("accept-edits", "approval-required", req, grants, workspace) == "deny", cmd
        assert proto.evaluate_permission("plan", "approval-required", req, grants, workspace) == "deny", cmd

    # Native `kind="delete"` tool targeting a catastrophic directory is also hard-denied despite session delete grant.
    del_win = {"toolCall": {"toolCallId": "cat_del", "kind": "delete", "locations": [{"path": r"C:\Windows"}]}}
    assert proto.evaluate_permission("accept-edits", "auto-accept-edits", del_win, grants, workspace) == "deny"


def test_auto_mode_allows_workspace_cache_and_temp_dir_cleanup(tmp_path):
    """Auto mode allows deleting workspace scratch/cache dirs while still prompting on normal project files or traversal."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    grants = proto.RuntimeGrants()

    allowed_cache_cmds = [
        "rm -rf temp/pt_arch",
        "rm -rf temp/*",
        f"Remove-Item -Recurse -Force {workspace / 'temp' / 'pt_arch'}",
        "Remove-Item -Recurse -Force .pytest_cache",
        "rm -rf server/__pycache__",
        "rm -rf webui/node_modules/.cache",
        f"pytest -q; Remove-Item -Recurse -Force {workspace / 'temp' / 'pt_1'}",
    ]
    for cmd in allowed_cache_cmds:
        req = {"toolCall": {"toolCallId": "c_ok", "kind": "execute", "rawInput": {"CommandLine": cmd}}}
        assert proto.evaluate_permission("accept-edits", "auto-accept-edits", req, grants, workspace) == "allow", cmd

    # Still ask for non-cache project files, traversal, mixed targets, or wildcards outside cache dirs.
    blocked_cmds = [
        "rm -rf temp/../server",
        "rm -rf temp*",
        "rm -rf temp/a server/app.py",
        f"Remove-Item -Recurse -Force {tmp_path / 'outside_temp'}",
        "Remove-Item -Recurse -Force dist",
    ]
    for cmd in blocked_cmds:
        req = {"toolCall": {"toolCallId": "c_ask", "kind": "execute", "rawInput": {"CommandLine": cmd}}}
        assert proto.evaluate_permission("accept-edits", "auto-accept-edits", req, grants, workspace) == "ask", cmd

    # Native `kind="delete"` inside workspace temp/ is allowed; normal file still prompts.
    del_temp = {"toolCall": {"toolCallId": "d_ok", "kind": "delete", "locations": [{"path": str(workspace / "temp" / "foo.txt")}]}}
    del_src = {"toolCall": {"toolCallId": "d_ask", "kind": "delete", "locations": [{"path": str(workspace / "server" / "main.py")}]}}
    assert proto.evaluate_permission("accept-edits", "auto-accept-edits", del_temp, grants, workspace) == "allow"
    assert proto.evaluate_permission("accept-edits", "auto-accept-edits", del_src, grants, workspace) == "ask"


def test_update_steps_and_plan_updates_flush_preceding_reply_into_progress_messages():
    norm = proto.SessionUpdateNormalizer()

    e1 = norm.normalize({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "阶段一：已完成检查"}})
    e2 = norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "call_steps_flush",
        "name": "update_steps",
        "title": "Run update_steps",
        "status": "in_progress",
        "kind": "other",
        "rawInput": {"steps": [{"title": "检查代码", "status": "done"}]},
    })
    e3 = norm.normalize({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "阶段二：准备收尾"}})
    e4 = norm.normalize({
        "sessionUpdate": "plan_update",
        "entries": [
            {"title": "检查代码", "status": "completed"},
            {"title": "输出结论", "status": "completed"},
        ],
    })
    e5 = norm.normalize({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "最终结论：全部完成"}})
    # Redundant identical plan snapshot after conclusion must NOT flush final answer into progress.
    e6 = norm.normalize({
        "sessionUpdate": "plan_update",
        "entries": [
            {"title": "检查代码", "status": "completed"},
            {"title": "输出结论", "status": "completed"},
        ],
    })
    norm.finish_turn()

    assert norm.progress_messages == ["阶段一：已完成检查", "阶段二：准备收尾"]
    assert norm.final_answer == "最终结论：全部完成"
    assert e2[0]["step"] == {"index": e1[0]["step"]["index"], "kind": "agent_response", "state": "DONE"}
    assert e2[1]["type"] == "steps.update"
    assert e4[0]["step"] == {"index": e3[0]["step"]["index"], "kind": "agent_response", "state": "DONE"}
    assert e4[1]["type"] == "steps.update"
    assert e6 == []
    assert e1[0]["step"]["index"] < e3[0]["step"]["index"] < e5[0]["step"]["index"]


def test_trailing_checklist_update_and_thought_do_not_swallow_final_answer():
    # Case 1: trailing update_steps(done) after final conclusion with no subsequent text.
    norm1 = proto.SessionUpdateNormalizer()
    norm1.normalize({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "最终结论：已修复"}})
    norm1.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "call_tail_steps",
        "name": "update_steps",
        "title": "Run update_steps",
        "status": "in_progress",
        "rawInput": {"steps": [{"title": "完成收尾", "status": "done"}]},
    })
    norm1.finish_turn()
    assert norm1.progress_messages == []
    assert norm1.final_answer == "最终结论：已修复"

    # Case 2: trailing plan_update + trailing agent_thought after final conclusion.
    norm2 = proto.SessionUpdateNormalizer()
    norm2.normalize({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "最终结论：测试通过"}})
    norm2.normalize({"sessionUpdate": "plan_update", "entries": [{"title": "校验", "status": "completed"}]})
    norm2.normalize({"sessionUpdate": "agent_thought", "content": {"type": "text", "text": "收尾检查完成"}})
    norm2.finish_turn()
    assert norm2.progress_messages == []
    assert norm2.final_answer == "最终结论：测试通过"


def test_disk_tracker_read_terminal_reply_upgrades_from_transcript_full(tmp_path):
    import json

    app_data = tmp_path / "app"
    cid = "33333333-4444-5555-6666-777777777777"
    logs_dir = app_data / "brain" / cid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    compact = logs_dir / "transcript.jsonl"
    full = logs_dir / "transcript_full.jsonl"
    compact.write_text("", encoding="utf-8")
    full.write_text("", encoding="utf-8")

    tracker = proto.DiskTaskActivityTracker(app_data, cid)
    tracker.prepare()
    assert tracker.read_terminal_reply() is None
    assert tracker.terminal_reply_after_wake is False

    # Non-terminal tool call planner response must not produce a terminal reply.
    with compact.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "PLANNER_RESPONSE",
            "step_index": 10,
            "status": "DONE",
            "content": "正在调用子代理",
            "tool_calls": [{"name": "invoke_subagent"}],
        }) + "\n")
    tracker.poll()
    assert tracker.read_terminal_reply() is None

    # Wake SYSTEM_MESSAGE followed by a truncated terminal PLANNER_RESPONSE in transcript.jsonl
    # and the full text in transcript_full.jsonl.
    full_conclusion = "已完成全仓代码级审计，以下是完整结论：" + ("详细条款。" * 600)
    with compact.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "SYSTEM_MESSAGE",
            "step_index": 11,
            "status": "DONE",
            "content": "The following is a <SYSTEM_MESSAGE>\n[Message] sender=sub-1 priority=MESSAGE_PRIORITY_HIGH content=Subagent finished",
        }) + "\n")
        fh.write(json.dumps({
            "type": "PLANNER_RESPONSE",
            "step_index": 12,
            "status": "DONE",
            "content": full_conclusion[:200] + "...",
            "truncated_fields": ["content"],
        }) + "\n")
    with full.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "PLANNER_RESPONSE",
            "step_index": 12,
            "status": "DONE",
            "content": full_conclusion,
        }) + "\n")

    snap = tracker.poll()
    assert snap.terminal_reply_observed is True
    assert tracker.saw_system_wake is True
    assert tracker.terminal_reply_after_wake is True
    assert tracker.read_terminal_reply() == full_conclusion

    # Reset clears cached terminal reply state.
    tracker.reset_terminal_reply()
    assert tracker.read_terminal_reply() is None
    assert tracker.terminal_reply_after_wake is False


def test_normalizer_avoids_duplicate_tool_and_steer_labels():
    norm = proto.SessionUpdateNormalizer()
    term_events = norm.normalize({
        "sessionUpdate": "terminal_update",
        "terminalId": "term-1",
        "command": "pytest tests -q",
        "exitStatus": {"exitCode": 0},
    })
    term_step = next(e["step"] for e in term_events if e.get("type") == "step.update")
    assert term_step["tool"] == "run_command"
    assert term_step["command"] == "pytest tests -q"

    steer_events = norm.emit_steer("   ")
    steer_step = next(e["step"] for e in steer_events if e.get("type") == "step.update")
    assert steer_step["tool"] == "user_steer"
    assert "detail" not in steer_step


def test_disk_tracker_reconciles_timer_without_desc_generic_cancel_inbox_and_manage_task_list(tmp_path):
    import json

    app_dir = tmp_path / "app"
    root = "11111111-2222-3333-4444-555555555555"
    child = "66666666-7777-8888-9999-aaaaaaaaaaaa"
    logs_dir = app_dir / "brain" / root / ".system_generated" / "logs"
    msg_dir = app_dir / "brain" / root / ".system_generated" / "messages"
    logs_dir.mkdir(parents=True)
    msg_dir.mkdir(parents=True)
    transcript = logs_dir / "transcript.jsonl"
    transcript.write_text("", encoding="utf-8")

    wall = [1_764_000_010.0]
    tracker = proto.DiskTaskActivityTracker(app_dir, root, wall_clock=lambda: wall[0])
    tracker.prepare()

    # 1. Non-daemon schedule whose GENERIC RUNNING line omits "Task Description: Timer: Ns"
    #    must still be classified as kind="timer" (not "command").
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2025-11-24T17:46:40+00:00",
            "tool_calls": [{
                "name": "schedule",
                "args": {"DurationSeconds": 60, "TimerCondition": child, "Prompt": "check child"},
            }],
        }) + "\n")
        fh.write(json.dumps({
            "step_index": 2,
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2025-11-24T17:46:40+00:00",
            "content": f"Tool is running as a background task with task id: {root}/task-76\nTask logs are available at: file:///tmp/task-76.log",
        }) + "\n")

    snap1 = tracker.poll()
    assert snap1.has_running_tasks is True
    assert snap1.has_running_command_tasks is False
    assert snap1.wait_remaining_seconds is not None and snap1.wait_remaining_seconds > 0

    # 2. Low-priority task cancellation landing in messages/*.json clears task-76 immediately,
    #    even before any SYSTEM_MESSAGE is written to transcript.jsonl.
    (msg_dir / "cancel-76.json").write_text(
        json.dumps({
            "id": "cancel-76",
            "sender": f"{root}/task-76",
            "priority": "MESSAGE_PRIORITY_LOW",
            "content": f'Task id "{root}/task-76" was canceled with result:\nTimer cancelled early',
        }),
        encoding="utf-8",
    )
    snap2 = tracker.poll()
    assert snap2.has_running_tasks is False
    assert snap2.has_running_command_tasks is False

    # Re-observing GENERIC RUNNING for an already-finished task must not resurrect it.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 3,
            "type": "GENERIC",
            "status": "RUNNING",
            "content": f"Tool is running as a background task with task id: {root}/task-76",
        }) + "\n")
    assert tracker.poll().has_running_tasks is False

    # 3. GENERIC DONE/ERROR with `Task id "..." was canceled` and `Task "..." failed` clear command tasks.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 4,
            "type": "GENERIC",
            "status": "RUNNING",
            "content": f"Tool is running as a background task with task id: {root}/task-77\nTask Description: pytest",
        }) + "\n")
        fh.write(json.dumps({
            "step_index": 5,
            "type": "GENERIC",
            "status": "RUNNING",
            "content": f"Tool is running as a background task with task id: {root}/task-78\nTask Description: build",
        }) + "\n")
    snap3 = tracker.poll()
    assert snap3.has_running_tasks is True
    assert snap3.has_running_command_tasks is True
    assert snap3.running_task_count == 2

    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 6,
            "type": "GENERIC",
            "status": "DONE",
            "content": f'Task id "{root}/task-77" was canceled with result: user stop',
        }) + "\n")
        fh.write(json.dumps({
            "step_index": 7,
            "type": "GENERIC",
            "status": "ERROR",
            "content": f'Task "{root}/task-78" failed with exit code 1',
        }) + "\n")
    snap4 = tracker.poll()
    assert snap4.has_running_tasks is False
    assert snap4.has_running_command_tasks is False

    # 4. GENERIC DONE with "No background tasks are currently running." clears any stale tracked tasks.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 8,
            "type": "GENERIC",
            "status": "RUNNING",
            "content": f"Tool is running as a background task with task id: {root}/task-79\nTask Description: rogue",
        }) + "\n")
    assert tracker.poll().has_running_tasks is True
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 9,
            "type": "GENERIC",
            "status": "DONE",
            "content": "No background tasks are currently running.",
        }) + "\n")
    assert tracker.poll().has_running_tasks is False


def test_wire_to_disk_task_reconciliation_upgrades_timers_and_respects_post_list_tasks(tmp_path):
    import json

    app_dir = tmp_path / "app"
    root = "aaaa1111-2222-3333-4444-bbbbbbbbbbbb"
    logs_dir = app_dir / "brain" / root / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    transcript = logs_dir / "transcript.jsonl"
    transcript.write_text("", encoding="utf-8")

    wall = [1_764_000_010.0]
    norm = proto.SessionUpdateNormalizer(clock=lambda: wall[0])
    tracker = proto.DiskTaskActivityTracker(app_dir, root, wall_clock=lambda: wall[0])
    tracker.prepare()

    # 1. Task-10 enters disk tracker without PLANNER_RESPONSE hint (misclassified as command),
    #    then wire schedule output reconciles it to kind="timer".
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 1,
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2025-11-24T17:46:40+00:00",
            "content": f"Tool is running as a background task with task id: {root}/task-10",
        }) + "\n")
    assert tracker.poll().has_running_command_tasks is True

    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-sched-10",
        "kind": "other",
        "title": "schedule",
        "status": "completed",
        "rawInput": {"DurationSeconds": 60, "TimerCondition": "any"},
        "rawOutput": {"output": f"Tool is running as a background task with task id: {root}/task-10"},
    })
    seq, evts = norm.drain_wire_task_events(0)
    assert tracker.reconcile_wire_events(evts) is True
    snap_timer = tracker.poll()
    assert snap_timer.has_running_tasks is True
    assert snap_timer.has_running_command_tasks is False
    assert snap_timer.wait_remaining_seconds is not None

    # 2. manage_task(status) with Status: RUNNING and noisy log text must NOT clear task-11;
    #    Status: COMPLETED must clear task-11.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 2,
            "type": "GENERIC",
            "status": "RUNNING",
            "content": f"Tool is running as a background task with task id: {root}/task-11\nTask Description: pytest",
        }) + "\n")
    assert tracker.poll().has_running_command_tasks is True

    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-status-run",
        "kind": "other",
        "title": "manage_task",
        "status": "completed",
        "rawInput": {"Action": "status", "TaskId": f"{root}/task-11"},
        "rawOutput": {"output": f"Task: {root}/task-11\nStatus: RUNNING\nLog: 3 tests completed; optional file not found"},
    })
    seq, evts = norm.drain_wire_task_events(seq)
    tracker.reconcile_wire_events(evts)
    assert tracker.poll().has_running_command_tasks is True

    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-status-done",
        "kind": "other",
        "title": "manage_task",
        "status": "completed",
        "rawInput": {"Action": "status", "TaskId": f"{root}/task-11"},
        "rawOutput": {"output": f"Task: {root}/task-11\nStatus: COMPLETED\nExit code: 0"},
    })
    seq, evts = norm.drain_wire_task_events(seq)
    tracker.reconcile_wire_events(evts)
    assert tracker.poll().has_running_command_tasks is False

    # 3. manage_task(list) -> "No background tasks are currently running." clears pre-list task-12
    #    but MUST preserve post-list task-13 started in the same reconciliation batch.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 3,
            "type": "GENERIC",
            "status": "RUNNING",
            "content": f"Tool is running as a background task with task id: {root}/task-12\nTask Description: old",
        }) + "\n")
        fh.write(json.dumps({
            "step_index": 4,
            "type": "GENERIC",
            "status": "RUNNING",
            "content": f"Tool is running as a background task with task id: {root}/task-13\nTask Description: new",
        }) + "\n")
    assert tracker.poll().running_task_count == 2

    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-list-empty",
        "kind": "other",
        "title": "manage_task",
        "status": "completed",
        "rawInput": {"Action": "list"},
        "content": [{"type": "content", "content": {"type": "text", "text": "No background tasks are currently running."}}],
    })
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-cmd-13",
        "kind": "execute",
        "title": "run_command",
        "status": "completed",
        "rawInput": {"CommandLine": "npm run build"},
        "rawOutput": {"output": f"Tool is running as a background task with task id: {root}/task-13"},
    })
    seq, evts = norm.drain_wire_task_events(seq)
    tracker.reconcile_wire_events(evts)
    snap_after_list = tracker.poll()
    assert snap_after_list.has_running_tasks is True
    assert snap_after_list.has_running_command_tasks is True
    assert snap_after_list.running_task_count == 1

    # 4. manage_task(kill) immediately pops task-13 via wire reconciliation.
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-kill-13",
        "kind": "other",
        "title": "manage_task",
        "status": "completed",
        "rawInput": {"Action": "kill", "TaskId": f"{root}/task-13"},
        "rawOutput": {"output": f'Task "{root}/task-13" cancelled.'},
    })
    seq, evts = norm.drain_wire_task_events(seq)
    tracker.reconcile_wire_events(evts)
    assert tracker.poll().has_running_tasks is False


def test_subagent_went_idle_without_reporting_transitions_to_standby_and_supports_rewake(tmp_path):
    """System notice 'Subagent <id> went idle without reporting...' clears working -> standby."""
    import json
    import os

    root = "11111111-1111-4111-8111-111111111111"
    child = "22222222-2222-4222-8222-222222222222"
    root_sys = tmp_path / "brain" / root / ".system_generated"
    child_sys = tmp_path / "brain" / child / ".system_generated"
    (root_sys / "subagents").mkdir(parents=True)
    (root_sys / "logs").mkdir(parents=True)
    (root_sys / "messages").mkdir(parents=True)
    (child_sys / "messages").mkdir(parents=True)

    (root_sys / "subagents" / f"{child}.json").write_text(
        json.dumps({
            "conversationId": child,
            "subagentDescriptor": {"typeName": "research", "role": "Silent Auditor"},
            "state": "SUBAGENT_STATE_ALIVE",
            "spawnStepIndex": 1,
        }),
        encoding="utf-8",
    )
    (child_sys / "messages" / "spawn.json").write_text(
        json.dumps({
            "sender": root,
            "sourceMetadata": {
                "tool": {
                    "conversationId": root,
                    "toolCall": {"id": "tc-sub-1", "name": "invoke_subagent"},
                }
            },
        }),
        encoding="utf-8",
    )
    transcript = root_sys / "logs" / "transcript.jsonl"
    transcript.write_text("", encoding="utf-8")

    # Initially working and tracked as detached child at work.
    assert proto.summarize_session_subagents_on_disk(tmp_path, root).state == "working"
    assert proto.read_detached_children_at_work(tmp_path, root, ["tc-sub-1"]) == ["tc-sub-1"]

    tracker = proto.DiskTaskActivityTracker(tmp_path, root)
    tracker.poll()

    # 1. System reports child went idle without reporting back -> transitions to standby.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 2,
            "type": "SYSTEM_MESSAGE",
            "content": (
                "[Message] sender=system priority=MESSAGE_PRIORITY_HIGH "
                f"content=Subagent {child} went idle without reporting anything back. "
                "Check its work, or send it a message at that id asking it to report back."
            ),
        }) + "\n")

    summary_idle = proto.summarize_session_subagents_on_disk(tmp_path, root)
    assert summary_idle.state == "standby"
    assert summary_idle.has_live is True
    assert summary_idle.has_busy is False
    snap1 = tracker.poll()
    assert child in snap1.reported_subagents
    assert proto.read_detached_children_at_work(
        tmp_path, root, ["tc-sub-1"], extra_reported_senders=snap1.reported_subagents
    ) == []

    # 2. Parent sends follow-up via send_message -> transitions back to working.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 3,
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"name": "send_message", "args": {"Recipient": json.dumps(child)}}],
        }) + "\n")

    assert proto.summarize_session_subagents_on_disk(tmp_path, root).state == "working"
    snap2 = tracker.poll()
    assert child in snap2.awakened_subagents

    # 3. Subsequent inbox message file (newer than transcript) with the same system notice -> standby again.
    inbox_msg = root_sys / "messages" / "idle_notice.json"
    inbox_msg.write_text(
        json.dumps({
            "sender": "system",
            "content": f"Subagent {child} went idle without reporting anything back.",
        }),
        encoding="utf-8",
    )
    t_mtime = transcript.stat().st_mtime + 2.0
    os.utime(inbox_msg, (t_mtime, t_mtime))

    assert proto.summarize_session_subagents_on_disk(tmp_path, root).state == "standby"
    assert proto.read_detached_children_at_work(tmp_path, root, ["tc-sub-1"]) == []
    snap3 = tracker.poll()
    assert child not in snap3.awakened_subagents
    assert child in snap3.reported_subagents


def test_disk_tracker_keeps_running_task_across_still_running_heartbeat_and_read_file(tmp_path):
    import json

    app_dir = tmp_path / "app"
    root = "33333333-4444-5555-6666-777777777777"
    logs_dir = app_dir / "brain" / root / ".system_generated" / "logs"
    tasks_dir = app_dir / "brain" / root / ".system_generated" / "tasks"
    msg_dir = app_dir / "brain" / root / ".system_generated" / "messages"
    for d in (logs_dir, tasks_dir, msg_dir):
        d.mkdir(parents=True)
    transcript = logs_dir / "transcript.jsonl"
    transcript.write_text("", encoding="utf-8")

    wall = [1_764_000_000.0]
    norm = proto.SessionUpdateNormalizer(clock=lambda: wall[0])
    tracker = proto.DiskTaskActivityTracker(app_dir, root, wall_clock=lambda: wall[0])
    tracker.prepare()

    # 1. Start a long-running background command (task-1169) and two timers (never vs any).
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 1,
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2025-11-24T17:46:40+00:00",
            "content": f"Tool is running as a background task with task id: {root}/task-1169\nTask Description: train.py",
        }) + "\n")
        fh.write(json.dumps({
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2025-11-24T17:46:40+00:00",
            "tool_calls": [
                {"name": "schedule", "args": {"DurationSeconds": 1800, "TimerCondition": "never", "Prompt": "keep"}},
                {"name": "schedule", "args": {"DurationSeconds": 1800, "TimerCondition": "any", "Prompt": "cancel_any"}},
            ],
        }) + "\n")
        fh.write(json.dumps({
            "step_index": 3,
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2025-11-24T17:46:40+00:00",
            "content": f"Tool is running as a background task with task id: {root}/task-1170\nTask Description: Timer: 1800s, Prompt: keep",
        }) + "\n")
        fh.write(json.dumps({
            "step_index": 4,
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2025-11-24T17:46:40+00:00",
            "content": f"Tool is running as a background task with task id: {root}/task-1171\nTask Description: Timer: 1800s, Prompt: cancel_any",
        }) + "\n")
    task_log = tasks_dir / "task-1169.log"
    task_log.write_text("epoch 1\n", encoding="utf-8")
    snap1 = tracker.poll()
    assert snap1.has_running_command_tasks is True
    assert snap1.running_task_count == 3

    # 2. "Background command is still running after 900s" arrives via BOTH messages/*.json and SYSTEM_MESSAGE.
    #    It must NOT pop task-1169, must NOT blacklist task-1169.log, and must keep TimerCondition="never" timer alive.
    wall[0] = 1_764_000_900.0
    (msg_dir / "heartbeat-1169.json").write_text(
        json.dumps({
            "id": "hb-1169",
            "timestamp": "2025-11-24T18:01:40+00:00",
            "sender": f"{root}/task-1169",
            "priority": "MESSAGE_PRIORITY_HIGH",
            "content": "Background command is still running after 900s: python -u train.py",
        }),
        encoding="utf-8",
    )
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 5,
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "created_at": "2025-11-24T18:01:40+00:00",
            "content": (
                "The following is a <SYSTEM_MESSAGE>\n\n<SYSTEM_MESSAGE>\n"
                f"[Message] timestamp=2025-11-24T18:01:40Z sender={root}/task-1169 priority=MESSAGE_PRIORITY_HIGH "
                "content=Background command is still running after 900s: python -u train.py\n"
                "</SYSTEM_MESSAGE>"
            ),
        }) + "\n")
    snap2 = tracker.poll()
    assert snap2.has_running_command_tasks is True
    assert snap2.has_running_tasks is True
    # task-1171 (TimerCondition="any") was cancelled; task-1169 (command) + task-1170 (never) remain.
    assert snap2.running_task_count == 2
    assert snap2.wait_remaining_seconds is not None and snap2.wait_remaining_seconds > 800.0
    seq_after_first_hb = snap2.timer_clear_seq

    # A second still-running heartbeat must NOT bump timer_clear_seq when only the "never" timer remains.
    wall[0] = 1_764_001_000.0
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 6,
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "created_at": "2025-11-24T18:03:20+00:00",
            "content": (
                f"[Message] timestamp=2025-11-24T18:03:20Z sender={root}/task-1169 priority=MESSAGE_PRIORITY_HIGH "
                "content=Background command is still running after 1000s: python -u train.py"
            ),
        }) + "\n")
    snap2b = tracker.poll()
    assert snap2b.timer_clear_seq == seq_after_first_hb
    assert snap2b.running_task_count == 2

    # Appending to task-1169.log MUST still register disk progress.
    with task_log.open("a", encoding="utf-8") as fh:
        fh.write("epoch 2\n")
    assert tracker.poll().progressed is True

    # 3. read_file output quoting sender= or Task id ... finished must NOT clear task-1169.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 7,
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2025-11-24T18:03:30+00:00",
            "content": (
                "Created At: 2025-11-24T18:03:30Z\nCompleted At: 2025-11-24T18:03:30Z\n"
                "Showing lines 1-2 of 2\n"
                f'1: sender={root}/task-1169\n2: Task id "{root}/task-1169" finished with result: fake'
            ),
        }) + "\n")
    assert tracker.poll().has_running_command_tasks is True

    # 4. manage_task(status) returning Status: RUNNING re-arms a prior-turn command (task-1120)
    #    even if its log snippet contains "Task id ... finished".
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-status-1120",
        "kind": "other",
        "title": "manage_task",
        "status": "completed",
        "rawInput": {"Action": "status", "TaskId": f"{root}/task-1120"},
        "rawOutput": {
            "output": (
                f"Task: {root}/task-1120\nStatus: RUNNING\nLog output:\n"
                f'Task id "{root}/task-1169" finished in earlier sample\n'
            )
        },
    })
    _, wire_evts = norm.drain_wire_task_events(0)
    assert tracker.reconcile_wire_events(wire_evts) is True
    snap4 = tracker.poll()
    assert snap4.has_running_command_tasks is True
    # task-1169 stayed alive, task-1120 was restored, task-1170 timer cleared by manage_task.
    assert snap4.running_task_count == 2

    # 5. Finishing task-1120 whose stdout quotes "Background command is still running" MUST still pop task-1120.
    wall[0] = 1_764_001_200.0
    (msg_dir / "done-1120.json").write_text(
        json.dumps({
            "id": "done-1120",
            "timestamp": "2025-11-24T18:06:40+00:00",
            "sender": f"{root}/task-1120",
            "priority": "MESSAGE_PRIORITY_HIGH",
            "content": (
                f'Task id "{root}/task-1120" finished with result:\nCommand exited with code 0.\n\n'
                "Command output:\ntest matched: Background command is still running after 900s"
            ),
        }),
        encoding="utf-8",
    )
    snap5 = tracker.poll()
    assert snap5.running_task_count == 1
    assert snap5.has_running_command_tasks is True

    # 6. Chronological inbox replay: an older heartbeat and a newer finish arriving in the same poll
    #    must leave task-1169 finished (never resurrected by the older heartbeat).
    wall[0] = 1_764_001_500.0
    (msg_dir / "aaa-done-1169.json").write_text(
        json.dumps({
            "id": "done-1169",
            "timestamp": "2025-11-24T18:11:40+00:00",
            "sender": f"{root}/task-1169",
            "priority": "MESSAGE_PRIORITY_HIGH",
            "content": f'Task id "{root}/task-1169" finished with result:\nCommand exited with code 0.',
        }),
        encoding="utf-8",
    )
    (msg_dir / "zzz-older-hb-1169.json").write_text(
        json.dumps({
            "id": "hb-old-1169",
            "timestamp": "2025-11-24T18:08:20+00:00",
            "sender": f"{root}/task-1169",
            "priority": "MESSAGE_PRIORITY_HIGH",
            "content": "Background command is still running after 1300s: python -u train.py",
        }),
        encoding="utf-8",
    )
    snap6 = tracker.poll()
    assert snap6.has_running_tasks is False
    assert snap6.has_running_command_tasks is False


def test_disk_tracker_dir_scan_prioritizes_active_tasks_and_newest_messages_over_limit(tmp_path):
    import json
    import os

    app_dir = tmp_path / "app"
    root = "88888888-9999-aaaa-bbbb-cccccccccccc"
    logs_dir = app_dir / "brain" / root / ".system_generated" / "logs"
    tasks_dir = app_dir / "brain" / root / ".system_generated" / "tasks"
    msg_dir = app_dir / "brain" / root / ".system_generated" / "messages"
    for d in (logs_dir, tasks_dir, msg_dir):
        d.mkdir(parents=True)
    transcript = logs_dir / "transcript.jsonl"
    transcript.write_text("", encoding="utf-8")

    base_ts = 1_764_000_000.0
    # Populate > _MAX_DISK_TASKS_FILES (256) older files whose names sort before task-999 / zzzz-latest.
    for i in range(265):
        tf = tasks_dir / f"task-{i:04d}.log"
        tf.write_text("old\n", encoding="utf-8")
        os.utime(tf, (base_ts + i, base_ts + i))
        mf = msg_dir / f"0000-{i:04d}.json"
        mf.write_text(json.dumps({"sender": "other", "content": "old"}), encoding="utf-8")
        os.utime(mf, (base_ts + i, base_ts + i))

    wall = [base_ts + 500.0]
    tracker = proto.DiskTaskActivityTracker(app_dir, root, wall_clock=lambda: wall[0])
    tracker.prepare()

    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": 1,
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2025-11-24T17:55:00+00:00",
            "content": f"Tool is running as a background task with task id: {root}/task-999\nTask Description: active",
        }) + "\n")
    active_log = tasks_dir / "task-999.log"
    active_log.write_text("step 1\n", encoding="utf-8")
    os.utime(active_log, (base_ts + 600.0, base_ts + 600.0))
    snap1 = tracker.poll()
    assert snap1.has_running_command_tasks is True

    # Even if active_log has an older mtime than 265 other logs, priority_names keeps it monitored!
    active_log.write_text("step 1\nstep 2\n", encoding="utf-8")
    os.utime(active_log, (base_ts - 10.0, base_ts - 10.0))
    assert tracker.poll().progressed is True

    # A brand-new UUID message named zzzz-finish.json (alphabetically after 265 files) is still picked up via mtime_desc.
    finish_msg = msg_dir / "zzzz-finish.json"
    finish_msg.write_text(
        json.dumps({
            "sender": f"{root}/task-999",
            "timestamp": "2025-11-24T17:56:00+00:00",
            "priority": "MESSAGE_PRIORITY_HIGH",
            "content": f'Task id "{root}/task-999" finished with result:\nCommand exited with code 0.',
        }),
        encoding="utf-8",
    )
    os.utime(finish_msg, (base_ts + 700.0, base_ts + 700.0))
    snap2 = tracker.poll()
    assert snap2.has_running_tasks is False
    assert snap2.has_running_command_tasks is False


def test_normalizer_has_active_command_tools_filters_daemons_mcp_and_non_commands():
    norm = proto.SessionUpdateNormalizer()
    assert norm.has_active_command_tools() is False

    # Non-command read tool -> False
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-read",
        "kind": "read",
        "title": "read_file",
        "status": "in_progress",
    })
    assert norm.has_active_command_tools() is False

    # MCP execute tool -> False
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-mcp",
        "kind": "execute",
        "title": "mcp_exec",
        "status": "in_progress",
        "_meta": {"is_mcp_tool_call": True},
    })
    assert norm.has_active_command_tools() is False

    # Daemon run_command (IsDaemon=True) -> False
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-daemon",
        "kind": "execute",
        "title": "run_command",
        "status": "in_progress",
        "rawInput": {"CommandLine": "npm run dev", "IsDaemon": True},
    })
    assert norm.has_active_command_tools() is False

    # Regular non-daemon run_command -> True while ACTIVE, False once completed
    norm.normalize({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-train",
        "kind": "execute",
        "title": "run_command",
        "status": "in_progress",
        "rawInput": {"CommandLine": "python -u train.py"},
    })
    assert norm.has_active_command_tools() is True

    norm.normalize({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc-train",
        "status": "completed",
    })
    assert norm.has_active_command_tools() is False

    # Open unlinked terminal -> True until exitStatus arrives
    norm.normalize({"sessionUpdate": "terminal_update", "terminalId": "term-1", "command": "python train.py"})
    assert norm.has_active_command_tools() is True
    norm.normalize({"sessionUpdate": "terminal_update", "terminalId": "term-1", "exitStatus": {"exitCode": 0}})
    assert norm.has_active_command_tools() is False


def test_normalizer_active_compaction_state_and_post_settle_reply_open():
    norm = proto.SessionUpdateNormalizer()
    assert norm.has_active_compaction() is False
    assert norm.has_compaction is False

    norm.prompt_settled = True
    norm.reply_open = False

    # Compaction starts mid-turn after prompt_settled -> marks active compaction & opens reply_open.
    norm.normalize({
        "sessionUpdate": "compaction_update",
        "status": "in_progress",
        "detail": "正在压缩上下文",
    })
    assert norm.has_compaction is True
    assert norm.has_active_compaction() is True
    assert norm.reply_open is True

    # usage_update arriving while compaction is still active must NOT close reply_open prematurely.
    norm.normalize({
        "sessionUpdate": "usage_update",
        "used": 420000,
        "size": 1048576,
    })
    assert norm.has_active_compaction() is True
    assert norm.reply_open is True

    # Streaming summary chunk keeps compaction active and reply_open True.
    norm.normalize({
        "sessionUpdate": "compaction_summary_chunk",
        "content": {"type": "text", "text": "Summary part 1"},
    })
    assert norm.has_active_compaction() is True
    assert norm.reply_open is True

    # Compaction finishes -> active compaction clears, reply_open stays True for the resumed reply.
    norm.normalize({
        "sessionUpdate": "compaction_update",
        "status": "completed",
    })
    assert norm.has_active_compaction() is False
    assert norm.reply_open is True

    # First post-compaction usage_update (context reset) consumes grace without closing reply_open.
    norm.normalize({
        "sessionUpdate": "usage_update",
        "used": 35000,
        "size": 1048576,
    })
    assert norm.reply_open is True

    # Subsequent usage_update (after resumed reply or second update) closes reply_open normally.
    norm.normalize({
        "sessionUpdate": "usage_update",
        "used": 38000,
        "size": 1048576,
    })
    assert norm.reply_open is False

    # Missing terminal compaction frame auto-closes on agent_message_chunk, and uppercase DONE is recognized.
    norm2 = proto.SessionUpdateNormalizer()
    norm2.normalize({"sessionUpdate": "compaction_update", "status": "in_progress"})
    assert norm2.has_active_compaction() is True
    norm2.normalize({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "继续回复"}})
    assert norm2.has_active_compaction() is False
    norm2.normalize({"sessionUpdate": "compaction_update", "status": "in_progress"})
    norm2.normalize({"sessionUpdate": "compaction_update", "status": "DONE"})
    assert norm2.has_active_compaction() is False


def test_audit_batch1_permission_reject_never_falls_back_to_allow_and_plan_beats_grants(tmp_path):
    # 1. reject_always mapped and default_option never picks an allow option
    params_reject_always = {
        "toolCall": {"kind": "execute", "title": "rm -rf /", "rawInput": {"CommandLine": "rm -rf /"}},
        "options": [
            {"optionId": "opt-reject-always", "name": "Reject Always", "kind": "reject_always"},
            {"optionId": "opt-allow-always", "name": "Allow Always", "kind": "allow_always"},
        ],
    }
    p1 = proto.extract_permission_prompt(params_reject_always)
    assert p1["option_map"]["reject_always"] == "opt-reject-always"
    assert p1["default_option"] == "opt-reject-always"

    params_allow_only = {
        "toolCall": {"kind": "execute", "title": "rm -rf /", "rawInput": {"CommandLine": "rm -rf /"}},
        "options": [
            {"optionId": "opt-allow-once", "name": "Allow Once", "kind": "allow_once"},
            {"optionId": "opt-allow-always", "name": "Allow Always", "kind": "allow_always"},
        ],
    }
    p2 = proto.extract_permission_prompt(params_allow_only)
    assert p2["default_option"] is None

    # 2. Catastrophic delete hard-deny checks rawInput paths even without locations
    grants = proto.RuntimeGrants()
    grants.record("delete")
    catastrophic_raw_delete = {
        "toolCall": {
            "kind": "delete",
            "title": "delete_file",
            "rawInput": {"TargetFile": "C:\\Windows"},
        }
    }
    assert proto.evaluate_permission("accept-edits", "auto-accept-edits", catastrophic_raw_delete, grants, tmp_path) == "deny"

    # 3. Plan mode takes precedence over historical session grants
    edit_grants = proto.RuntimeGrants()
    edit_grants.record("edit")
    edit_params = {
        "toolCall": {
            "kind": "edit",
            "title": "edit_file",
            "rawInput": {"file_path": str(tmp_path / "a.py")},
        }
    }
    assert proto.evaluate_permission("plan", "auto-accept-edits", edit_params, edit_grants, tmp_path) == "ask"


def test_audit_batch3_subagent_tracker_wal_idle_without_report_and_grandchild_wakeup(tmp_path):
    import json
    import sqlite3
    from server.services import agy_subagent_tracker as tracker_mod

    app_dir = tmp_path / "app"
    root = "11111111-1111-1111-1111-111111111111"
    child = "22222222-2222-2222-2222-222222222222"
    grand = "33333333-3333-3333-3333-333333333333"
    convs = app_dir / "conversations"
    convs.mkdir(parents=True)

    root_sub = app_dir / "brain" / root / ".system_generated" / "subagents"
    root_sub.mkdir(parents=True)
    (root_sub / f"{child}.json").write_text(
        json.dumps({"conversationId": child, "state": "SUBAGENT_STATE_ALIVE", "spawnStepIndex": 1, "subagentDescriptor": {"role": "Lead"}}),
        encoding="utf-8",
    )

    # 1. WAL write flips child status to WAITING_FOR_USER (6) -> tracker detects WAL change without invalidate()
    db_file = convs / f"{child}.db"
    conn = sqlite3.connect(db_file)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER, step_payload BLOB)")
    conn.execute("INSERT INTO steps (idx, step_type, status, step_payload) VALUES (1, 1, 2, X'')")
    conn.commit()
    conn.close()

    tracker = tracker_mod.SubagentSessionTracker(cache_ttl=0.0)
    s1 = tracker.snapshot(app_dir, root, force=True)
    assert s1.state == "working"

    # Keep a read txn open so WAL stays uncheckpointed while writing status=6
    reader = sqlite3.connect(db_file)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM steps").fetchall()
    writer = sqlite3.connect(db_file)
    writer.execute("UPDATE steps SET status=6 WHERE idx=1")
    writer.commit()
    writer.close()
    try:
        assert (convs / f"{child}.db-wal").is_file()
        s2 = tracker.snapshot(app_dir, root, force=True)
        assert s2.state == "blocked"
    finally:
        reader.close()

    # Reset status to normal done and test "went idle without reporting" in parent inbox -> standby
    w2 = sqlite3.connect(db_file)
    w2.execute("UPDATE steps SET status=3 WHERE idx=1")
    w2.commit()
    w2.close()
    p_msg = app_dir / "brain" / root / ".system_generated" / "messages"
    p_msg.mkdir(parents=True, exist_ok=True)
    (p_msg / "idle_notice.json").write_text(
        json.dumps({"sender": "system", "content": f"Subagent {child} went idle without reporting."}),
        encoding="utf-8",
    )
    s3 = tracker.snapshot(app_dir, root, force=True)
    assert s3.state == "standby"

    # 2. Grandchild re-awakened via send_message in child transcript -> reported as working
    c_sub = app_dir / "brain" / child / ".system_generated" / "subagents"
    c_sub.mkdir(parents=True)
    (c_sub / f"{grand}.json").write_text(
        json.dumps({"conversationId": grand, "state": "SUBAGENT_STATE_ALIVE", "spawnStepIndex": 1, "subagentDescriptor": {"role": "Leaf"}}),
        encoding="utf-8",
    )
    c_msg = app_dir / "brain" / child / ".system_generated" / "messages"
    c_msg.mkdir(parents=True)
    (c_msg / "g_done.json").write_text(json.dumps({"sender": grand, "content": "phase 1 done"}), encoding="utf-8")
    c_logs = app_dir / "brain" / child / ".system_generated" / "logs"
    c_logs.mkdir(parents=True)
    (c_logs / "transcript.jsonl").write_text(
        json.dumps({
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "tool_calls": [{"name": "send_message", "args": {"Recipient": grand, "Message": "do phase 2"}}],
        }) + "\n",
        encoding="utf-8",
    )
    s4 = tracker.snapshot(app_dir, root, force=True)
    by_id = {it.conversation_id: it for it in s4.items}
    assert by_id[grand].state == "working"







