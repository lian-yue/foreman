"""Optional staged execution using the same planning, discussion, dispatch and review capabilities."""
import json

from . import audit, panel, readable, reply_json, roles


def plan(config, providers, job, task, draft=None):
    maximum = config["workflow"]["max_stages"]
    request = (f"Agree on a framework appropriate to this task: objective, scope, applicable conventions, deliverables, "
               f"and up to {maximum} milestones. Use fewer where sufficient. A milestone describes an outcome, "
               "not its implementation. Defer design details and executor choice until that milestone. "
               'Return JSON {"basis":"decisions and applicable standards","milestones":["outcome", ...]}. For a fully specified step you may use {"outcome":"...", "settled_by":"existing rule or user decision"} instead. '
               "Compare alternatives, including ones members propose.\n\n" + task)
    return panel.discuss(config, providers, job, "plan", request, draft=draft, proposal_schema="roadmap",
                         validate=lambda value: roadmap(value, maximum))


def roadmap(draft, maximum):
    result = reply_json.select(draft, lambda obj: roadmap_fields(obj, maximum))
    if result is None:
        raise ValueError("expected a JSON roadmap with basis and milestones")
    return result


def roadmap_fields(obj, maximum):
    if not isinstance(obj, dict) or not isinstance(obj.get("basis"), str) or not obj["basis"].strip():
        raise ValueError("plan needs a basis for its decisions")
    items = obj.get("milestones")
    if not isinstance(items, list) or not 1 <= len(items) <= maximum:
        raise ValueError("plan needs one to max_stages milestone outcomes")
    for item in items:
        if isinstance(item, str) and item.strip():
            continue
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k].strip()
                                                  for k in ("outcome", "settled_by")):
            raise ValueError("each milestone needs an outcome and, for direct execution, a settled basis")
    return obj["basis"], items


def stage_design(config, providers, job, milestone, history, mode, tier):
    options = config["workflow"].get("executors", {})
    request = (f"Decide how to deliver only this milestone: {milestone}\n"
               f"Use the previous results. The outer mode is {mode}; never broaden it. "
               f"Available executor choices are the default {tier} tier, or these configured names: "
               f"{', '.join(options) or '(none)'}. Members may propose a different method, deliverable structure, "
               "standard or sequence. Identify what can be done directly under a settled rule and its "
               "acceptance check. Resolve conflicting assumptions under the applicable standard or established "
               "interoperable practice. State the source and tradeoff. Defer later milestones. "
               'Return JSON {"task":"specific brief","basis":"why","mode":"read or write","executor":"default or configured name"}.')
    result = panel.discuss(config, providers, job, "plan", readable.render(config, {}, history, request),
                           proposal_schema="stage", validate=lambda value: parse_stage(value, options))
    if result["status"] not in panel.ACCEPTED:
        raise ValueError("stage discussion stopped: " + result["status"])
    return parse_stage(result["draft"], options)


def parse_stage(draft, options):
    result = reply_json.select(draft, lambda obj: stage_fields(obj, options))
    if result is None:
        raise ValueError("expected a JSON stage with task, basis, mode and executor")
    return result


def stage_fields(obj, options):
    if not isinstance(obj, dict) or not all(isinstance(obj.get(k), str) and obj[k].strip() for k in ("task", "basis")):
        raise ValueError("stage design requires a concrete task and basis")
    executor = obj.get("executor")
    if obj.get("mode") not in ("read", "write") or not isinstance(executor, str) or executor not in {"default", *options}:
        raise ValueError("stage design selected an unavailable mode or executor")
    return obj


def execute(config, providers, job, task, tier, mode, announce):
    from .run import unique_name
    preferences = config["workflow"]
    if int(preferences["max_revisions"]) < 0 or int(preferences["max_stages"]) < 1:
        raise ValueError("workflow needs max_stages >= 1 and max_revisions >= 0")
    announce("Planning", task)
    proposal = plan(config, providers, job, task)
    if proposal["status"] not in panel.ACCEPTED:
        raise ValueError("planning stopped: " + proposal["status"])
    basis, milestones = roadmap(proposal["draft"], preferences["max_stages"])
    announce("Decisions and standards (" + proposal["status"] + ")", basis)
    job.fixed_context = dict(roles.fixed_context(job), rules=[*roles.fixed_context(job).get("rules", ()),
                             "Agreed framework within the owner's original request:\n" + basis])
    history = ["Original task:\n" + task, "Agreed framework and constraints:\n" + basis]
    outputs = []
    for number, item in enumerate(milestones, 1):
        job.role_scope = f"stage-{number}"
        milestone = item if isinstance(item, str) else item["outcome"]
        announce(f"Stage {number}", milestone)
        direct = isinstance(item, dict) and preferences["direct_settled"]
        if direct:
            stage = {"task": milestone, "basis": item["settled_by"], "mode": mode, "executor": "default"}
        else:
            stage = stage_design(config, providers, job, milestone, history, mode, tier)
        announce("Selected approach and executor", stage["basis"] + " · " + stage["executor"])
        history.append("Stage decision:\n" + json.dumps(stage, ensure_ascii=False))
        work = stage["task"]
        stage_mode = "read" if mode == "read" else stage["mode"]
        audit.record(job, "stage", milestone, {"decision": True}, source="workflow",
                     outcome="direct" if direct else "discussed", basis=stage["basis"],
                     evidence={"stage": number, "mode": stage_mode, "executor": stage["executor"]})
        for attempt in range(1 + int(preferences["max_revisions"])):
            name = unique_name("stage")
            args = ["run", "--name", name, "-C", job.cd, "--mode", stage_mode, "--quiet",
                    "--timeout", str(job.timeout), "--context-input", "--consult", preferences["consult"]]
            if stage["executor"] == "default":
                args += ["--tier", tier]
            else:
                words = preferences["executors"][stage["executor"]]
                args += ["--use", words]
                if "api" in words.lower().split():
                    args.append("--user-asked")
            message = json.dumps({"context": roles.fixed_context(job), "history": history, "request": work}, ensure_ascii=False)
            code, out, err = roles.invoke(args, message, job.timeout + 15, job.roles.stop, live=True, parent=job.run_name)
            while code == 9:
                if not any(c.strip().split(":")[0] in ("host", "self") for c in preferences["consult"].split(",")):
                    raise ValueError(f"stage {number}: consultation could not resolve: {out}")
                from . import hostbridge
                answer = hostbridge.ask(job, "Answer the stage worker's question:\n" + out, history, job.timeout)
                if not answer:
                    raise ValueError(f"stage {number} awaits an answer in {name}")
                code, out, err = roles.invoke(["send", name, "--quiet", "--timeout", str(job.timeout)],
                                              answer, job.timeout + 15, job.roles.stop, live=True, parent=job.run_name)
            if code:
                raise ValueError(f"stage {number} stopped in {name} (exit {code}): {err or out}")
            history.append(f"Stage {number} result:\n{out}")
            announce(f"Stage {number} result", out)
            if not preferences["review"]:
                break
            question = ("Does the actual result satisfy the task and agreed constraints? Inspect evidence as needed. "
                        "Give reasons and any corrections.\n" + milestone + "\nBasis: " + stage["basis"] +
                        "\nRequested work: " + work + "\nReported result:\n" + out)
            if number == len(milestones):
                question += ("\nThis is the last milestone. Also check the original request as a whole, "
                             "including its deliverables and exclusions. Ask for earlier results if needed.")
            verdict = panel.review(config, providers, job, "work", question, history=history)
            audit.record(job, "work", work, verdict, source="review")
            announce("Read-only review", json.dumps(verdict, ensure_ascii=False))
            if verdict["decision"] is True:
                break
            if verdict["decision"] is None or attempt == preferences["max_revisions"]:
                raise ValueError(f"stage {number} has no passing review")
            work = stage["task"] + "\nAddress this review:\n" + json.dumps(verdict["votes"], ensure_ascii=False)
        outputs.append({"milestone": milestone, "basis": stage["basis"], "conversation": name, "result": out})
    return {"task": task, "basis": basis, "results": outputs}
