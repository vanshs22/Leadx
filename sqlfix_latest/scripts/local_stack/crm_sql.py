"""Routing rules, bulk edit, lead fields and results by source against the real database.
Run: WITH_WORKER=0 stack.sh python scripts/local_stack/crm_sql.py"""
import asyncio

from bank_sql import sql
from e2e_lib import seed_tenant

from fastapi import HTTPException

from app.api.prod import crm_tools_api as tools
from app.integrations.prod import email_outreach, sequences
from app.middleware.auth import TenantContext


def lead(n: int, state: str) -> str:
    return sql(f"insert into leads_global (fingerprint,name,state,city,category,source) values (gen_random_uuid()::text,'Lead {n}','{state}','Town','hvac contractor','osm') returning id").split()[0]


def main() -> None:
    tid = seed_tenant("Routing")["tenant_id"]
    for who in ("a@example.com", "b@example.com", "c@example.com"):
        sql(f"insert into tenant_members (tenant_id,email,role,status) values ('{tid}','{who}','member','active')")
    ctx = TenantContext(tenant_id=tid, role="owner", user_id="u", email="o@example.com")
    rules = tools.Routing(rules=[tools.Rule(state="NY", trade="hvac", to=["a@example.com", "b@example.com"], max_open=3, backup="c@example.com")])
    asyncio.run(tools.set_routing(tid, rules, ctx))
    ids = [lead(n, "NY") for n in range(8)] + [lead(9, "TX")]
    values = ",".join(f"('{i}','{tid}','hvac')" for i in ids)
    sql(f"insert into lead_assignments (lead_id,tenant_id,vertical) values {values}")
    got = sql(f"select coalesce(a.assigned_to,'-')||':'||count(*) from lead_assignments a join leads_global g on g.id=a.lead_id where a.tenant_id='{tid}' and g.state='NY' group by a.assigned_to order by 1")
    assert got.split() == ["a@example.com:3", "b@example.com:3", "c@example.com:2"], got
    assert sql(f"select count(*) from lead_assignments a join leads_global g on g.id=a.lead_id where a.tenant_id='{tid}' and g.state='TX' and a.assigned_to is null") == "1"

    aids = sql(f"select id from lead_assignments where tenant_id='{tid}' order by id limit 3").split()
    done = asyncio.run(tools.bulk_update(tid, tools.BulkChange(assignment_ids=aids, assigned_to="", priority="high", add_tag="vip"), ctx))
    assert done["updated"] == 3, done
    assert sql(f"select count(*) from lead_assignments where tenant_id='{tid}' and priority='high' and 'vip' = any(tags) and assigned_to is null") == "3"

    asyncio.run(tools.add_lead_field(tid, tools.FieldDef(label="Roof age", field_type="number"), ctx))
    assert [f["field_key"] for f in asyncio.run(tools.lead_fields(tid, ctx))["fields"]] == ["roof_age"]

    sql(f"update lead_assignments set last_replied_at = now() where id = '{aids[0]}'")
    result = asyncio.run(tools.by_source(tid, 30, ctx))["sources"]
    assert result == [{"source": "osm", "leads": 9, "replied": 1, "meetings": 0, "won": 0, "revenue": 0.0}], result
    email_checks(tid, ctx, aids[0])
    print("crm checks passed")


def email_checks(tid: str, ctx: TenantContext, assignment: str) -> None:
    rid = sql(f"insert into email_replies (tenant_id,assignment_id,from_email,subject,message_id,metadata,category) values ('{tid}','{assignment}','guest@example.org','Quote','<m1@x>','{{\"to\":\"me@shop.example\"}}','question') returning id").split()[0]
    asyncio.run(tools.set_reply(tid, rid, tools.ReplyState(snooze_days=3, assigned_to="a@example.com"), ctx))
    sent = []

    async def fake(tenant_id, to, subject, markup, text, **kw):
        sent.append((to, subject, kw.get("extra_headers")))
        return {"ok": True}

    email_outreach.send_for_tenant = fake
    assert asyncio.run(tools.answer_reply(tid, rid, tools.ReplyText(body="Tuesday works"), ctx))["sent"]
    assert sent == [("guest@example.org", "Re: Quote", {"In-Reply-To": "<m1@x>", "References": "<m1@x>"})], sent
    try:
        asyncio.run(tools.answer_reply(tid, rid, tools.ReplyText(body="again"), ctx))
    except HTTPException as exc:
        assert exc.status_code == 409
    else:
        raise AssertionError("answered twice")
    # A second click that read the reply before the first one was saved: the database refuses it.
    real, stale = tools._reply, {"id": rid, "tenant_id": tid, "from_email": "guest@example.org", "metadata": {}, "category": "question"}

    async def before(*_a):
        return stale

    tools._reply = before
    try:
        asyncio.run(tools.answer_reply(tid, rid, tools.ReplyText(body="twice"), ctx))
    except HTTPException as exc:
        assert exc.status_code == 409 and len(sent) == 1, (exc.detail, sent)
    else:
        raise AssertionError("sent twice")
    tools._reply = real
    assert sql(f"select metadata->>'done', metadata->>'assigned_to' from email_replies where id='{rid}'") == "true|a@example.com"

    step = {"subject": "No site?", "body_html": "<p>x</p>", "only_if": "no_website"}
    seq = asyncio.run(sequences.create_sequence(tid, "Branch", [step, {"subject": "All", "body_html": "<p>y</p>", "delay_days": 3}]))
    sql(f"update leads_global set website='https://a.example' where id in (select lead_id from lead_assignments where id='{assignment}')")
    sql(f"insert into email_sequence_enrollments (tenant_id,sequence_id,assignment_id,current_step,next_send_at,status) values ('{tid}','{seq['id']}','{assignment}',0,now(),'active')")
    sql(f"delete from email_replies where tenant_id='{tid}'")
    asyncio.run(sequences.process_due_sends())
    row = sql(f"select current_step, status, next_send_at <= now() from email_sequence_enrollments where sequence_id='{seq['id']}'")
    assert row == "1|active|t", row


if __name__ == "__main__":
    main()
