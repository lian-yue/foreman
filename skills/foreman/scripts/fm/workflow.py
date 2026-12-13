"""Optional staged execution using the same planning, discussion, dispatch and review capabilities."""
import copy
import json
from pathlib import Path

from . import audit, members, panel, parallel, readable, reply_json, roles


def plan(config, providers, job, task, draft=None):
    maximum = config["workflow"]["max_stages"]
    request = (f"Agree on a framework appropriate to this task: objective, scope, applicable conventions, deliverables, "
               f"and up to {maximum} milestones. Use fewer where sufficient. A milestone describes an outcome, "
               "not its implementation. Preserve existing architecture, APIs and settled practices. Mark those steps settled. "
               "Leave competing directions open as a decision milestone. Defer design details and executor choice until that milestone. "
               'Return JSON {"basis":"decisions and applicable standards","milestones":["outcome", ...]}. For a fully specified step you may use {"outcome":"...", "settled_by":"existing rule or user decision"} instead. '
               'Group independent outcomes as {"parallel":[{"outcome":"...", "writes":[], "settled_by":null}, ...]}. '
               "Empty writes means read-only; name disjoint relative write scopes for independent edits. "
               "Keep branches with data dependencies in separate ordered stages. "
               "Begin the basis with your own brief interpretation of the requested outcome, its material constraints "
               "and how the team will proceed. Identify consequential choices for their respective milestones.\n\n" + task)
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
    count = 0
    for item in items:
        if isinstance(item, dict) and "parallel" in item:
            branches = item["parallel"]
            if not isinstance(branches, list) or not branches:
                raise ValueError("a parallel group needs independent branches")
            for branch in branches:
                if (not isinstance(branch, dict) or not isinstance(branch.get("outcome"), str) or not branch["outcome"].strip()
                        or not isinstance(branch.get("writes"), list)
                        or not all(isinstance(p, str) and p and not any(ch in p for ch in "*?[") for p in branch["writes"])
                        or branch.get("settled_by") is not None and not isinstance(branch["settled_by"], str)):
                    raise ValueError("a parallel branch needs an outcome and explicit literal write scopes")
            count += len(branches)
            continue
        count += 1
        if isinstance(item, str) and item.strip():
            continue
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k].strip()
                                                  for k in ("outcome", "settled_by")):
            raise ValueError("each milestone needs an outcome and, for direct execution, a settled basis")
    if count > maximum:
        raise ValueError("parallel branches count toward max_stages")
    return obj["basis"], items


STAGE_FORMAT = 'Return JSON {"task":"specific brief","basis":"why","mode":"read or write","executor":"default or configured name"}.'


def assess_stage(config, job, milestone, history, settings, pool, mode):
    assessment = panel.ask_chair(config, job, "plan", settings, pool, [],
                                 f"Assess only the current milestone: {milestone}. The allowed mode is {mode}. Consider previous results. "
                                 "If existing standards, APIs, architecture or an established practice settle it, "
                                 "cite that basis and set decision to null. Leave ordinary implementation details "
                                 "to the worker. For material disagreement or multiple viable directions, identify "
                                 "the specific open decision without recommending a solution. "
                                 'Return {"basis":"evidence","decision":"specific open question"}.',
                                 history, schema="stage-assessment")

    def assessment_fields(obj):
        basis, choice = obj.get("basis"), obj.get("decision")
        if (isinstance(basis, str) and basis.strip() and "decision" in obj and
                (choice is None or isinstance(choice, str) and choice.strip())):
            return basis, choice

    assessed = reply_json.select(assessment or "", assessment_fields)
    if assessed is None:
        raise ValueError("stage assessment needs a basis and an explicit decision or null")
    return assessed


def independent_designs(config, job, request, settings, pool, options):
    diverse = dict(settings)
    for field in ("min_members", "min_models", "min_platforms"):
        diverse[field] = max(2, settings.get(field, 1))

    def propose(seat):
        response = roles.ask(config, job, "stage-proposal", seat.words(),
                             request + "\nIndependently propose one viable direction. Cite the tradeoff "
                             "and how the executor will verify this milestone. " + STAGE_FORMAT, [],
                             settings.get("timeout_seconds", 600), reuse=False, seat=seat, schema="stage", kind="plan")
        try:
            return parse_stage(response or "", options)
        except ValueError:
            return None

    workers = parallel.limits(config, job.run_name)["plan"]
    seats, designs, skipped = panel.collect(pool, diverse, propose, lambda seats, designs: bool(designs), workers=workers)
    if len({s.provider.vendor for s in seats}) < 2 or len({s.model for s in seats}) < 2:
        raise ValueError("independent stage proposals require two available vendors and two models; "
                         f"received: {[s.label() for s in seats]}, unavailable or invalid: {skipped}")
    candidates = [dict(member=s.label(), proposal=d) for s, d in zip(seats, designs)]
    comparison = request + "\nIndependent candidates:\n" + json.dumps(candidates, ensure_ascii=False)

    def screen(seat):
        assessment = roles.ask(config, job, "stage-screen", seat.words(),
                               comparison + "\nScreen the candidates. Identify viable directions, incompatible "
                               "constraints and strengths worth combining. Give reasons in a short comparison.",
                               [], settings.get("timeout_seconds", 600), reuse=False, seat=seat, kind="plan")
        if not assessment:
            raise ValueError(f"no candidate screening from {seat.label()}")
        return {"member": seat.label(), "assessment": assessment}

    assessments = parallel.batch(seats, screen, workers)
    return seats, comparison + "\nMembers' screening:\n" + json.dumps(assessments, ensure_ascii=False)


def stage_design(config, providers, job, milestone, history, mode, tier):
    options = config["workflow"].get("executors", {})
    request = (f"Decide how to deliver only this milestone: {milestone}\n"
               f"Use the previous results. The outer mode is {mode}; never broaden it. "
               f"Available executor choices are the default {tier} tier, or these configured names: "
               f"{', '.join(options) or '(none)'}. Members may propose a different method, deliverable structure, "
               "standard or sequence. Identify what can be done directly under a settled rule and its "
               "acceptance check. Resolve conflicting assumptions under the applicable standard or established "
               "interoperable practice. State the source and tradeoff. Defer later milestones.")
    settings = config["panels"]["plan"]
    pool = members.seats(config, providers, settings["members"])
    basis, choice = assess_stage(config, job, milestone, history, settings, pool, mode)
    if choice is None and config["workflow"]["direct_settled"]:
        return {"task": milestone, "basis": basis, "mode": mode, "executor": "default"}, True

    request = readable.render(config, {}, history, request + "\nAssessment: " + basis)
    proposers = []
    if choice:
        request += "\nCurrent decision: " + choice
        proposers, request = independent_designs(config, job, request, settings, pool, options)
        request += ("\nUse the screening and applicable constraints to select a viable candidate or "
                    "combine compatible strengths. In the basis explain which alternatives were retained or "
                    "discarded and why. Each voting member must check that comparison. If none are viable, "
                    "raise the objection in discussion.")
    result = panel.discuss(config, providers, job, "plan", request + "\n" + STAGE_FORMAT,
                           proposal_schema="stage", validate=lambda value: parse_stage(value, options), incumbents=proposers)
    if result["status"] not in panel.ACCEPTED:
        raise ValueError("stage discussion stopped: " + result["status"])
    return parse_stage(result["draft"], options), False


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
    preferences = config["workflow"]
    if int(preferences["max_revisions"]) < 0 or int(preferences["max_stages"]) < 1:
        raise ValueError("workflow needs max_stages >= 1 and max_revisions >= 0")
    announce("Planning", task)
    proposal = plan(config, providers, job, task)
    if proposal["status"] not in panel.ACCEPTED:
        raise ValueError("planning stopped: " + proposal["status"])
    basis, milestones = roadmap(proposal["draft"], preferences["max_stages"])
    announce("Understanding, approach and standards (" + proposal["status"] + ")", basis)
    job.fixed_context = dict(roles.fixed_context(job), rules=[*roles.fixed_context(job).get("rules", ()),
                             "Agreed framework within the owner's original request:\n" + basis])
    history = ["Original task:\n" + task, "Agreed framework and constraints:\n" + basis]
    outputs = []
    for number, item in enumerate(milestones, 1):
        final = number == len(milestones)
        if not isinstance(item, dict) or "parallel" not in item:
            outputs.append(run_stage(config, providers, copy.copy(job), item, history, mode, tier, number, final, [], announce))
            continue
        branches = item["parallel"]
        ownership = []
        for branch in branches:
            roots = [Path(job.cd, p).resolve() for p in branch["writes"]] if mode == "write" else []
            if any(not p.is_relative_to(Path(job.cd)) or p == Path(job.cd) for p in roots):
                raise ValueError("parallel writes must stay in a declared subpath of the task")
            if any(a.is_relative_to(b) or b.is_relative_to(a) for a in roots for b in ownership):
                raise ValueError("parallel branches have overlapping write scopes")
            ownership.extend(roots)
        def execute_branch(pair):
            index, branch = pair
            local_history = list(history)
            branch_mode = "write" if mode == "write" and branch["writes"] else "read"
            result = run_stage(config, providers, copy.copy(job), branch, local_history, branch_mode, tier,
                               f"{number}.{index}", False, branch["writes"] if branch_mode == "write" else [], announce)
            return result, local_history[len(history):]
        finished = parallel.batch(enumerate(branches, 1), execute_branch, parallel.limits(config, job.run_name)["subagent"])
        for result, additions in finished:
            outputs.append(result)
            history.extend(additions)
        if final and preferences["review"]:
            verdict = panel.review(config, providers, job, "work", "Do the combined results satisfy the owner's full request?\n" +
                                   "\n".join(r["result"] for r, _ in finished), history=history)
            audit.record(job, "work", task, verdict, source="combined review")
            announce("Combined review", json.dumps(verdict, ensure_ascii=False))
            if verdict["decision"] is not True:
                raise ValueError("parallel results have no passing combined review")
    return {"task": task, "basis": basis, "results": outputs}


def run_stage(config, providers, job, item, history, mode, tier, number, final, writes, announce):
    from .run import unique_name
    preferences = config["workflow"]
    job.role_scope = f"stage-{number}"
    milestone = item if isinstance(item, str) else item["outcome"]
    announce(f"Stage {number}", milestone)
    direct = isinstance(item, dict) and item.get("settled_by") and preferences["direct_settled"]
    if direct:
        stage = {"task": milestone, "basis": item["settled_by"], "mode": mode, "executor": "default"}
    else:
        stage, direct = stage_design(config, providers, job, milestone, history, mode, tier)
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
        for path in writes:
            args += ["--writes", path]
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
        if final:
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
    return {"milestone": milestone, "basis": stage["basis"], "conversation": name, "result": out}
