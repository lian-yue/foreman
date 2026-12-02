"""Questions an agent asks while working: answered through a chain, like approvals.

Agents are told (config consult.preamble) to stop and end their reply with a line starting with
consult.marker ("QUESTION:") when they need a decision or information they can't find. A reply
with a question goes to the chain (config consult.chain, or --consult per run), in order:
  model:<words>  another model answers it (any platform/account/model a request can name),
                 read-only, from the task and the question; an "UNSURE" answer passes it on
  host / self[:model]
                 the run pauses and reports the question (exit 9) to the dispatching agent, which
                 answers from its own context, after talking it over with the user, its own
                 subagent (self:<model>) or other agents, with `foreman send <name> "<answer>"`
An answer goes back to the agent as the next turn of the same conversation; at most
consult.max_rounds questions per run are answered this way.
"""
import json

from .backends import one_line


def chain_of(config, job):
    chain = getattr(job, "consult", None) or (config.get("consult") or {}).get("chain") or ["host"]
    return [c.strip() for c in (chain.split(",") if isinstance(chain, str) else chain) if c.strip()]


def question_in(config, text):
    """The question an answer ends with (from the marker line on), or None."""
    marker = (config.get("consult") or {}).get("marker", "QUESTION:")
    if not marker or not text:
        return None
    at = text.rfind(marker)
    if at < 0 or (at > 0 and text[at - 1] not in "\n"):
        return None
    return text[at + len(marker):].strip() or None


def preamble(config, job):
    """What the brief tells the agent about asking; nothing when nobody would answer."""
    return (config.get("consult") or {}).get("preamble", "") if chain_of(config, job) else ""


def ask_model(config, job, words, question):
    from . import readable, roles
    request = ("Answer the question against the owner's task and applicable rules. "
               'If earlier conversation is needed, return {"need":"specific missing evidence"}. '
               "If unresolved, reply UNSURE.\n\n" + question)
    def ask(excerpts):
        return roles.ask(config, job, "consult", words, request, excerpts, timeout=600)
    history = readable.history(job, config["context"]["max_messages"])
    reply, _ = readable.gather(config, roles.role_context(job, "consult"), request, history, config["consult"], ask)
    return reply if reply and not reply.upper().startswith("UNSURE") else None


def answer(config, job, question, echo):
    """(answer, who) from the chain; (None, "host") when the dispatcher has to answer (pause)."""
    for who in chain_of(config, job):
        if who == "none":
            return None, "none"
        if who.startswith("panel:"):
            from . import panel, readable, roles
            from .providers import all_providers
            providers = all_providers(config)
            prompt = question + '\nIf the discussion needs more context, agree on {"need":"specific missing evidence"}.'
            def ask(excerpts):
                request = readable.render(config, {}, excerpts, prompt)
                result = panel.discuss(config, providers, job, who.partition(":")[2], request)
                return result["draft"] if result["status"] in panel.ACCEPTED else None
            history = readable.history(job, config["context"]["max_messages"])
            reply, _ = readable.gather(config, roles.fixed_context(job), prompt, history, config["consult"], ask)
            if reply:
                return reply, who
            continue
        if who.startswith("model:"):
            words = who[len("model:"):].strip()
            echo(f"asking {words}: {one_line(question, 200)}")
            text = ask_model(config, job, words, question)
            if text:
                echo(f"{words} answered: {one_line(text, 300)}")
                return text, words
            echo(f"{words} couldn't answer; passing it on")
            continue
        if who == "host" or who == "self" or who.startswith("self:"):
            return None, who
    return None, "host"


def hint(who):
    if who.startswith("self:"):
        return f"talk it over with your own {who[5:]} subagent, then answer"
    if who == "self":
        return "talk it over with your own subagent, then answer"
    return "answer from what you know of the work, or talk it over with the user or other agents first"


def native_answers(config, job, questions, echo):
    """Answers for a platform's own ask-the-user request (Codex requestUserInput) during a turn. A
    turn can't pause, so only the chain's model approvers can answer; otherwise the agent is told to
    ask at the end of its turn."""
    models_only = [c for c in chain_of(config, job) if c.startswith(("model:", "panel:"))]
    out = {}
    for q in questions:
        text = q.get("question") or q.get("header") or json.dumps(q, ensure_ascii=False)
        ans = answer(config, dict_job(job, consult=models_only), text, echo)[0] if models_only else None
        out[q.get("id") or text] = {"answers": [ans or "No answer is available during the turn. If you need one, "
                                                       "finish your turn with a line starting with QUESTION:."]}
    return out


def dict_job(job, **over):
    import argparse
    return argparse.Namespace(**dict(vars(job), **over))
