-- PERFORMANCE AUDIT (T1025): synthetic, fake-data-only seed for a THROWAWAY LOCAL database.
-- Never run against a real database. Load ONLY via seed_large_tenant.py (loopback check + session guard).
-- As a second line of defence, the guard block below aborts unless the session sets perf.allow_seed
-- AND the server address is loopback / a unix socket. Creates tenant "Perf Large" (33333333-...) with
-- 20k customers/conversations, 600k messages, 5k quotations, 3k products. Owner = seeded dev owner.
begin;
do $guard$
begin
  if coalesce(current_setting('perf.allow_seed', true), '') <> 'yes-local-throwaway' then
    raise exception 'seed_large_tenant.sql refused: use scripts/perf_audit/seed_large_tenant.py';
  end if;
  if inet_server_addr() is not null and not (inet_server_addr() <<= '127.0.0.0/8'::inet or inet_server_addr() = '::1'::inet) then
    raise exception 'seed_large_tenant.sql refused: server is not loopback';
  end if;
end
$guard$;
insert into tenants (id,name,slug,status) values ('33333333-3333-4333-8333-333333333333','Perf Large','perf-large','active') on conflict do nothing;
insert into tenant_users (tenant_id,user_id,role,status) values ('33333333-3333-4333-8333-333333333333','aaaaaaaa-0000-4000-8000-000000000001','owner','active') on conflict do nothing;
insert into tenant_channels (id,tenant_id,channel_type,phone_number_id,waba_id,display_phone_number,status,is_default)
 values ('c0000000-0000-4000-8000-000000000033','33333333-3333-4333-8333-333333333333','whatsapp','perf-phone-id-3','perf-waba','+15550100033','active',true) on conflict do nothing;
insert into tenant_settings (tenant_id,timezone,currency) values ('33333333-3333-4333-8333-333333333333','Africa/Nairobi','KES') on conflict do nothing;

insert into customers (id,tenant_id,wa_id,name,phone_normalized,created_at,updated_at,last_interaction_at)
select md5('cust'||g)::uuid,'33333333-3333-4333-8333-333333333333','2557000'||lpad(g::text,5,'0'),
       'Fake Customer '||g,'+2557000'||lpad(g::text,5,'0'),
       now()-(g||' minutes')::interval, now()-(g||' minutes')::interval, now()-(g||' minutes')::interval
from generate_series(1,20000) g;

insert into conversations (id,tenant_id,customer_id,channel_id,provider_conversation_id,status,created_at,updated_at,last_message_at,ai_mode,needs_attention)
select md5('conv'||g)::uuid,'33333333-3333-4333-8333-333333333333',md5('cust'||g)::uuid,'c0000000-0000-4000-8000-000000000033','pc-'||g,
       case when g%10=0 then 'archived' else 'open' end,
       now()-(g||' minutes')::interval, now()-(g||' minutes')::interval, now()-(g||' minutes')::interval,
       case when g%3=0 then 'human' else 'ai_active' end, g%25=0
from generate_series(1,20000) g;

insert into messages (tenant_id,channel_id,conversation_id,direction,sender_type,provider_message_id,message_type,body_text,received_at,created_at,updated_at,delivery_status)
select '33333333-3333-4333-8333-333333333333','c0000000-0000-4000-8000-000000000033',md5('conv'||c)::uuid,
       case when m%2=1 then 'inbound' else 'outbound' end, case when m%2=1 then 'customer' else 'assistant' end,
       'pm-'||c||'-'||m,'text','Fake message '||m||' of conversation '||c,
       now()-((c*2+(30-m)))*interval '1 minute', now()-((c*2+(30-m)))*interval '1 minute', now()-((c*2+(30-m)))*interval '1 minute','delivered'
from generate_series(1,20000) c, generate_series(1,30) m;

insert into quotations (id,tenant_id,quotation_number,customer_name,customer_wa_id,issue_date,expiry_date,currency,subtotal,total,tax_treatment,status,created_at,source)
select md5('q'||g)::uuid,'33333333-3333-4333-8333-333333333333','Q-'||lpad(g::text,6,'0'),'Fake Customer '||g,'2557000'||lpad(g::text,5,'0'),
       current_date,current_date+30,'KES',1000,1000,'none','issued',now()-(g||' minutes')::interval,'dashboard'
from generate_series(1,5000) g;

insert into products (id,tenant_id,name,category,is_active,sort_order,created_at,updated_at)
select md5('p'||g)::uuid,'33333333-3333-4333-8333-333333333333','Fake Product '||g,'cat'||(g%20),true,g,now(),now()
from generate_series(1,3000) g;
commit;
analyze;
