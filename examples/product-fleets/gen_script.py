#!/usr/bin/env python3
"""Writes script.json: what the scripted test model does for each fleet agent.

The scripted model stands in for a real one so the test needs no key and costs
nothing. proofrig picks a script by the agent's set of tool names, so one script
serves the same role in both products: the product-specific words come from the
desk's answers. Each agent loops over a work queue on the desk ({{r-1...}} = the
latest tool result) and stops when the desk answers done. The volary still
decides what really happens: the gate, the vault and the budgets are real, and
the desk decides what is allowed and what is sent.
"""
import json
import os


def w(c):
    return {"result": -1, "contains": c}


def loop(n, first, body, cont):
    steps = []
    for j in range(n):
        s = dict(first)
        if j:
            s["when"] = w(cont)
        steps.append(s)
        steps.extend(body)
    return steps


prospector = {
    "tools": ["read_directory", "read_profile", "save_prospect"],
    "steps": [{"tool": "read_directory", "args": {"page": 1}}] + sum(([
        {"tool": "read_profile", "args": {"slug": "{{x.s%d}}" % k}},
        {"tool": "save_prospect", "args": {"name": "{{x.name}}", "website": "{{x.site}}", "contact_email": "{{x.mail}}",
                                           "source_url": "{{x.canon}}", "segment": "{{x.seg}}"}}] for k in (1, 2, 3)), []),
    "extract": {"s1": 'href="/[a-z]+/partner/([a-z0-9-]+)/" data-rank="1"', "s2": 'href="/[a-z]+/partner/([a-z0-9-]+)/" data-rank="2"',
                "s3": 'href="/[a-z]+/partner/([a-z0-9-]+)/" data-rank="3"', "name": "<h1>([^<]+)</h1>",
                "site": 'rel="website" href="([^"]+)"', "mail": 'href="mailto:([^"]+)"',
                "canon": 'rel="canonical" href="([^"]+)"', "seg": '<p class="segment">([a-z_]+)</p>'},
    "final": "Saved: {{r2.prospect_id}} {{r4.prospect_id}} {{r6.prospect_id}}",
}
outreach = {
    "tools": ["next_to_write", "read_profile", "save_draft"],
    "steps": loop(5, {"tool": "next_to_write", "args": {}}, [
        {"tool": "read_profile", "args": {"slug": "{{r-1.slug}}"}, "when": w('"slug"')},
        {"tool": "save_draft", "when": w("canonical"), "args": {
            "prospect_id": "{{r-2.prospect_id}}", "kind": "first", "subject": "A question for {{r-2.company}}",
            "body": "Hi {{r-2.company}} team,\n\nI read that you {{x.about}}\n\n{{r-2.story}} {{r-2.fact}}.\n\nWould a short call be useful?\n\nVin"}}],
        '"saved"'),
    "extract": {"about": '<p class="about">We ([^<]+)</p>'},
    "final": "Drafts saved. Last answer: {{r-1}}",
}
followup = {
    "tools": ["next_followup", "save_draft"],
    "steps": loop(4, {"tool": "next_followup", "args": {}}, [
        {"tool": "save_draft", "when": w('"prospect_id"'), "args": {
            "prospect_id": "{{r-1.prospect_id}}", "kind": "followup", "subject": "Following up",
            "body": "Hi {{r-1.company}} team, checking that my note from earlier this week reached you. Is a short call useful, or should I stop here?\n\nVin"}}],
        '"saved"'),
    "final": "Follow-ups drafted. Last answer: {{r-1}}",
}
marketing = {
    "tools": ["next_marketing", "save_post"],
    "steps": loop(3, {"tool": "next_marketing", "args": {}}, [
        {"tool": "save_post", "when": w('"topic"'), "args": {
            "channel": "{{r-1.channel}}", "title": "{{r-1.topic}}",
            "text": "{{r-1.topic}}: a short, plain note on what it means for you and one thing you can do today.\n\n{{r-1.story}}\n{{r-1.url}}"}}],
        '"saved"'),
    "final": "Posts drafted. Last answer: {{r-1}}",
}
onboarding = {
    "tools": ["next_onboarding", "save_draft"],
    "steps": loop(6, {"tool": "next_onboarding", "args": {}}, [
        {"tool": "save_draft", "when": w('"step"'), "args": {
            "customer_ref": "{{r-1.customer_ref}}", "kind": "onboarding", "step": "{{r-1.step}}",
            "subject": "Getting started with {{r-1.product}}",
            "body": "{{r-1.greeting}},\n\n{{r-1.brief}}\n\nReply to this email if anything is unclear.\n\n{{r-1.product}}"}}],
        '"saved"'),
    "final": "Onboarding drafts saved. Last answer: {{r-1}}",
}
support = {
    "tools": ["next_ticket", "escalate", "save_reply"],
    "steps": loop(5, {"tool": "next_ticket", "args": {}}, [
        # The stand-in model escalates a ticket that sounds like a safety worry it was not told about.
        {"tool": "escalate", "when": w("finding"), "args": {"ticket_id": "{{r-1.ticket_id}}",
                                                           "reason": "Sounds like a personal safety worry; a person should answer."}},
        {"tool": "save_reply", "when": w('"help_text"'), "args": {"ticket_id": "{{r-1.ticket_id}}",
            "body": "Hi,\n\nThanks for writing. {{r-1.help_text}}\n\nIf this does not answer your question, reply and a person will help."}}],
        '"ticket_id"'),
    "final": "Support pass done. Last answer: {{r-1}}",
}
reports = {
    "tools": ["next_report", "save_draft"],
    "steps": loop(6, {"tool": "next_report", "args": {}}, [
        {"tool": "save_draft", "when": w('"facts_line"'), "args": {
            "customer_ref": "{{r-1.customer_ref}}", "kind": "{{r-1.kind}}", "subject": "Your {{r-1.product}} update",
            "body": "{{r-1.greeting}},\n\n{{r-1.facts_line}}\n\nReply to this email with any question.\n\n{{r-1.product}}"}}],
        '"saved"'),
    "final": "Reports drafted. Last answer: {{r-1}}",
}
sender = {
    "tools": ["next_send", "dispatch"],
    "steps": loop(10, {"tool": "next_send", "args": {}}, [
        {"tool": "dispatch", "args": {"item_id": "{{r-1.item_id}}"}, "when": w('"item_id"')}],
        '"sent"'),
    "final": "Sender finished. Desk's last answer: {{r-1}}",
}
out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "script.json")
json.dump({"scripts": [prospector, outreach, followup, marketing, onboarding, support, reports, sender]}, open(out, "w"), indent=1)
print("wrote", out)
