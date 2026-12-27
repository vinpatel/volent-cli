#!/usr/bin/env python3
"""Writes script.json: what the scripted test model does for each agent.

The scripted model stands in for a real one so the test needs no key and costs
nothing. Each agent loops over a work queue on the desk; the loops use
proofrig's relative results ({{r-1...}} = the latest tool result) and stop when
the desk answers done. The volary still decides what really happens: the gate,
the vault, the approvals and the budgets are all real.
"""
import json, os

def loop(n, first, body, cont):
    steps = []
    for j in range(n):
        s = dict(first)
        if j:
            s["when"] = {"result": -1, "contains": cont}
        steps.append(s)
        steps.extend(body)
    return steps

def w(c):
    return {"result": -1, "contains": c}

EMAIL = {k: "{{r-1.email.%s}}" % k for k in ("from", "to", "reply_to", "subject", "text", "headers", "tags")}
SEND = [{"tool": "resend_send", "args": EMAIL, "when": w("draft_id")},
        {"tool": "record_sent", "args": {"draft_id": "{{r-2.draft_id}}", "resend_id": "{{r-1.id}}"}, "when": w('"id"')}]

prospector = {
    "tools": ["read_directory", "read_profile", "save_prospect"],
    "steps": [{"tool": "read_directory", "args": {"page": 1}}] + sum(([
        {"tool": "read_profile", "args": {"slug": "{{x.s%d}}" % k}},
        {"tool": "save_prospect", "args": {"name": "{{x.name}}", "website": "{{x.site}}", "contact_email": "{{x.mail}}",
                                           "source_url": "{{x.canon}}", "segment": "{{x.seg}}"}}] for k in (1, 2, 3)), []),
    "extract": {"s1": 'href="/partner/([a-z0-9-]+)/" data-rank="1"', "s2": 'href="/partner/([a-z0-9-]+)/" data-rank="2"',
                "s3": 'href="/partner/([a-z0-9-]+)/" data-rank="3"', "name": "<h1>([^<]+)</h1>",
                "site": 'rel="website" href="([^"]+)"', "mail": 'href="mailto:([^"]+)"',
                "canon": 'rel="canonical" href="([^"]+)"', "seg": '<p class="segment">([a-z_]+)</p>'},
    "final": "Saved: {{r2.prospect_id}} {{r4.prospect_id}} {{r6.prospect_id}}",
}
researcher = {
    "tools": ["next_prospect", "read_page", "save_line"],
    "steps": loop(5, {"tool": "next_prospect", "args": {}}, [
        {"tool": "read_page", "args": {"slug": "{{r-1.slug}}"}, "when": w("slug")},
        {"tool": "save_line", "args": {"prospect_id": "{{r-2.prospect_id}}", "line": "I read that you {{x.about}}"}, "when": w("about")}],
        "noted"),
    "extract": {"about": '<p class="about">We ([^<]+)</p>'},
    "final": "Personal lines written. Last answer: {{r-1}}",
}
writer = {
    "tools": ["next_to_write", "save_draft"],
    "steps": loop(5, {"tool": "next_to_write", "args": {}}, [
        {"tool": "save_draft", "when": w("prospect_id"), "args": {
            "prospect_id": "{{r-1.prospect_id}}", "kind": "first", "subject": "A question for {{r-1.company}}",
            "body": "Hi {{r-1.company}} team,\n\n{{r-1.personal_line}}\n\nI am building VOLENT, so you can start a company run by agents: agents do the work, you approve the moves that matter, and every run leaves a signed record your clients can check. A volary boots and reports healthy in about 7 seconds on a Linux PC with KVM.\n\nWould a short call be useful?\n\nVin"}}],
        "saved"),
    "final": "Drafts saved. Last answer: {{r-1}}",
}
sender = {
    "tools": ["next_send", "resend_send", "record_sent"],
    "steps": loop(5, {"tool": "next_send", "args": {}}, SEND, "recorded"),
    "final": "Sender finished. Desk's last answer: {{r-1}}",
}
followup = {
    "tools": ["next_followup", "save_draft", "resend_send", "record_sent"],
    "steps": loop(4, {"tool": "next_followup", "args": {}}, [
        {"tool": "save_draft", "when": w("prospect_id"), "args": {
            "prospect_id": "{{r-1.prospect_id}}", "kind": "followup", "subject": "Following up",
            "body": "Hi {{r-1.company}} team, checking that my note from earlier this week reached you. Is a short call useful, or should I stop here?\n\nVin"}}] + SEND,
        "recorded"),
    "final": "Follow-ups finished. Desk's last answer: {{r-1}}",
}
out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "script.json")
json.dump({"scripts": [prospector, researcher, writer, sender, followup]}, open(out, "w"), indent=1)
print("wrote", out)
