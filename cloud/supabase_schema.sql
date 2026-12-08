-- ============================================================================
--  Хмарна база каси (Supabase / PostgreSQL) — схема v6 (v2: функції складу, вхідні документи каси; v3: редагування картки, ціни точок; v4: каса бере довідник із хмари; v5: керування складами й прив'язкою кас; v6: залишок перед чеком, мінусові залишки)
--  Виконати один раз: Supabase → SQL Editor → New query → вставити весь файл → Run.
--  Повторний запуск безпечний (CREATE … IF NOT EXISTS / OR REPLACE).
--
--  Принципи:
--   • кількості — у тисячних (1000 = 1 шт / 1 кг), гроші — у копійках (як у касі й Checkbox);
--   • залишок — журнал рухів по складах (movements), таблиця stock — його сума, яку веде сервер;
--   • писати можна лише через функції kasa_* (RPC) — вони перевіряють роль і проводять документ
--     атомарно; документ з тим самим id вдруге не проводиться (черга каси може повторювати відправку);
--   • читати таблиці може лише користувач із профілем (kasa_profiles), магазину — окрема роль 'shop'.
-- ============================================================================

create extension if not exists pgcrypto;

-- ---------- довідники ----------
create table if not exists kasa_warehouses (
  id            uuid primary key default gen_random_uuid(),
  name          text not null,
  kind          text not null default 'store' check (kind in ('store', 'warehouse', 'online')),
  fiscal_number text,                         -- фіскальний номер каси Checkbox (для точки)
  active        boolean not null default true,
  created_at    timestamptz not null default now()
);
create unique index if not exists kasa_warehouses_name on kasa_warehouses(name);

create table if not exists kasa_profiles (     -- хто це: касир / склад / адміністратор / інтернет-магазин
  user_id       uuid primary key,             -- auth.users.id
  role          text not null default 'cashier' check (role in ('admin', 'cashier', 'storekeeper', 'shop')),
  warehouse_id  uuid references kasa_warehouses(id),
  name          text,
  created_at    timestamptz not null default now()
);
-- v5: касу перевели на іншу точку — звідки й коли (офлайн-чеки попередньої точки ще приймаються туди)
alter table kasa_profiles add column if not exists prev_warehouse_id uuid references kasa_warehouses(id);
alter table kasa_profiles add column if not exists warehouse_changed_at timestamptz;

create table if not exists kasa_groups (
  id            uuid primary key default gen_random_uuid(),
  name          text not null unique,
  parent_id     uuid references kasa_groups(id),
  updated_at    timestamptz not null default now()
);

create table if not exists kasa_goods (
  id            uuid primary key default gen_random_uuid(),
  code          text not null unique,         -- код товару (як у касі й Checkbox)
  name          text not null,
  barcodes      text[] not null default '{}',
  uktzed        text,
  is_weight     boolean not null default false,
  price         bigint not null default 0,    -- базова ціна, коп.
  tax_codes     int[] not null default '{}',
  group_name    text,
  cost          bigint,                       -- остання собівартість, коп.
  supplier      text,
  track_stock   boolean not null default true,
  deleted       boolean not null default false,
  updated_at    timestamptz not null default now(),
  updated_by    uuid
);
create index if not exists kasa_goods_updated on kasa_goods(updated_at);
create index if not exists kasa_goods_barcodes on kasa_goods using gin(barcodes);

create table if not exists kasa_prices (       -- ціна точки, якщо відрізняється від базової
  good_id       uuid references kasa_goods(id) on delete cascade,
  warehouse_id  uuid references kasa_warehouses(id) on delete cascade,
  price         bigint not null,
  updated_at    timestamptz not null default now(),
  primary key (good_id, warehouse_id)
);

-- ---------- документи й рухи ----------
create table if not exists kasa_documents (
  id              uuid primary key,           -- генерує клієнт: повторна відправка не дублює
  kind            text not null check (kind in ('SUPPLY', 'WRITEOFF', 'SALE', 'RETURN', 'TRANSFER', 'INVENTORY', 'ORDER')),
  status          text not null default 'posted' check (status in ('posted', 'cancelled')),
  warehouse_id    uuid not null references kasa_warehouses(id),
  to_warehouse_id uuid references kasa_warehouses(id),   -- переміщення
  party           text,                       -- постачальник / причина / покупець
  doc_no          text,
  external_id     text,                       -- id чека Checkbox, № замовлення магазину
  total           bigint,                     -- сума документа, коп.
  lines           jsonb not null default '[]',-- знімок рядків, як їх надіслав клієнт
  meta            jsonb not null default '{}',
  created_at      timestamptz not null,       -- час на касі (може бути офлайн, раніше за posted_at)
  posted_at       timestamptz not null default now(),
  author          uuid,
  device          text
);
create index if not exists kasa_documents_wh on kasa_documents(warehouse_id, created_at desc);
create index if not exists kasa_documents_ext on kasa_documents(external_id);

create table if not exists kasa_movements (
  id            bigserial primary key,
  document_id   uuid not null references kasa_documents(id) on delete cascade,
  good_id       uuid not null references kasa_goods(id),
  warehouse_id  uuid not null references kasa_warehouses(id),
  qty           bigint not null,              -- ± тисячні
  cost          bigint,
  price         bigint,
  created_at    timestamptz not null
);
create index if not exists kasa_movements_good on kasa_movements(good_id, warehouse_id, created_at);

create table if not exists kasa_stock (        -- сума рухів; веде kasa_post_document
  warehouse_id  uuid references kasa_warehouses(id) on delete cascade,
  good_id       uuid references kasa_goods(id) on delete cascade,
  qty           bigint not null default 0,
  updated_at    timestamptz not null default now(),
  primary key (warehouse_id, good_id)
);
create index if not exists kasa_stock_updated on kasa_stock(updated_at);

-- ---------- службове ----------
create or replace function kasa_me() returns kasa_profiles
language sql stable security definer set search_path = public as $$
  select * from kasa_profiles where user_id = auth.uid()
$$;

create or replace function kasa_require(roles text[]) returns kasa_profiles
language plpgsql stable security definer set search_path = public as $$
declare p kasa_profiles;
begin
  select * into p from kasa_profiles where user_id = auth.uid();
  if p.user_id is null then
    raise exception 'Користувач не має профілю в kasa_profiles' using errcode = '42501';
  end if;
  if not (p.role = any(roles)) then
    raise exception 'Роль «%» не має доступу до цієї дії', p.role using errcode = '42501';
  end if;
  return p;
end $$;

-- ---------- RLS: читати можна з профілем, писати — лише через функції ----------
alter table kasa_warehouses enable row level security;
alter table kasa_profiles   enable row level security;
alter table kasa_groups     enable row level security;
alter table kasa_goods      enable row level security;
alter table kasa_prices     enable row level security;
alter table kasa_documents  enable row level security;
alter table kasa_movements  enable row level security;
alter table kasa_stock      enable row level security;

do $$
declare t text;
begin
  foreach t in array array['kasa_warehouses', 'kasa_groups', 'kasa_goods', 'kasa_prices', 'kasa_stock'] loop
    execute format('drop policy if exists %I on %I', t || '_read', t);
    execute format('create policy %I on %I for select to authenticated using ((select kasa_me()).user_id is not null)', t || '_read', t);
  end loop;
  -- документи й рухи: адміністратор і склад бачать усе, каса — свою точку, магазин — нічого
  foreach t in array array['kasa_documents', 'kasa_movements'] loop
    execute format('drop policy if exists %I on %I', t || '_read', t);
    execute format($p$create policy %I on %I for select to authenticated using (
      (select role from kasa_me()) in ('admin', 'storekeeper')
      or ((select role from kasa_me()) = 'cashier' and warehouse_id = (select warehouse_id from kasa_me())))$p$, t || '_read', t);
  end loop;
end $$;
drop policy if exists kasa_profiles_read on kasa_profiles;
create policy kasa_profiles_read on kasa_profiles for select to authenticated
  using (user_id = auth.uid() or (select role from kasa_me()) = 'admin');

-- ============================================================================
--  RPC для каси
-- ============================================================================

-- хто я, моя точка, час сервера
create or replace function kasa_whoami() returns jsonb
language plpgsql stable security definer set search_path = public as $$
declare p kasa_profiles; w kasa_warehouses;
begin
  p := kasa_require(array['admin', 'cashier', 'storekeeper', 'shop']);
  select * into w from kasa_warehouses where id = p.warehouse_id;
  return jsonb_build_object('user_id', p.user_id, 'role', p.role, 'name', p.name, 'schema', 6, 'server_time', now(),
    'warehouse', case when w.id is null then null else jsonb_build_object('id', w.id, 'name', w.name, 'kind', w.kind,
                                                                           'fiscal_number', w.fiscal_number) end,
    'warehouses', (select coalesce(jsonb_agg(jsonb_build_object('id', id, 'name', name, 'kind', kind) order by name), '[]')
                   from kasa_warehouses where active));
end $$;

-- товари: створити або оновити за кодом (каса шле те, що змінила в себе)
create or replace function kasa_upsert_goods(goods jsonb) returns jsonb
language plpgsql security definer set search_path = public as $$
declare p kasa_profiles; g jsonb; n int := 0;
begin
  p := kasa_require(array['admin', 'cashier', 'storekeeper']);
  for g in select * from jsonb_array_elements(goods) loop
    if coalesce(trim(g->>'code'), '') = '' or coalesce(trim(g->>'name'), '') = '' then
      raise exception 'Товар без коду або назви: %', g using errcode = '22023';
    end if;
    if g ? 'group_name' and coalesce(g->>'group_name', '') <> '' then
      insert into kasa_groups(name) values (g->>'group_name') on conflict (name) do nothing;
    end if;
    insert into kasa_goods as k (code, name, barcodes, uktzed, is_weight, price, tax_codes, group_name, cost, supplier,
                                 track_stock, deleted, updated_at, updated_by)
    values (trim(g->>'code'), g->>'name',
            coalesce((select array_agg(x) from jsonb_array_elements_text(g->'barcodes') x where x <> ''), '{}'),
            nullif(g->>'uktzed', ''), coalesce((g->>'is_weight')::boolean, false), coalesce((g->>'price')::bigint, 0),
            coalesce((select array_agg(x::int) from jsonb_array_elements_text(g->'tax_codes') x), '{}'),
            nullif(g->>'group_name', ''), (g->>'cost')::bigint, nullif(g->>'supplier', ''),
            coalesce((g->>'track_stock')::boolean, true), coalesce((g->>'deleted')::boolean, false), now(), p.user_id)
    on conflict (code) do update set
      name = excluded.name, barcodes = excluded.barcodes, uktzed = excluded.uktzed, is_weight = excluded.is_weight,
      -- каса знає лише «свою» ціну: якщо в точки є окрема ціна, правка каси йде в неї, а не в базову
      price = case when p.warehouse_id is not null and exists (select 1 from kasa_prices x where x.good_id = k.id
                                                               and x.warehouse_id = p.warehouse_id)
                   then k.price else excluded.price end,
      tax_codes = excluded.tax_codes,
      group_name = case when g ? 'group_name' then excluded.group_name else k.group_name end,
      cost = coalesce(excluded.cost, k.cost), supplier = coalesce(excluded.supplier, k.supplier),
      track_stock = excluded.track_stock, deleted = excluded.deleted, updated_at = now(), updated_by = p.user_id;
    update kasa_prices x set price = coalesce((g->>'price')::bigint, x.price), updated_at = now()
     where x.warehouse_id = p.warehouse_id and x.price is distinct from (g->>'price')::bigint
       and x.good_id = (select id from kasa_goods where code = trim(g->>'code'));
    n := n + 1;
  end loop;
  return jsonb_build_object('saved', n, 'server_time', now());
end $$;

-- провести документ: рядки [{code, qty (тисячні; для INVENTORY — фактичний залишок), cost?, price?, name?}]
-- Повторна відправка того самого id нічого не змінює й повертає {duplicate: true}.
-- Продаж і повернення проводяться завжди (чек уже фіскалізовано), навіть якщо залишок піде в мінус.
create or replace function kasa_post_document(doc jsonb) returns jsonb
language plpgsql security definer set search_path = public as $$
declare
  p kasa_profiles; did uuid := (doc->>'id')::uuid; kind text := upper(doc->>'kind');
  wh uuid; to_wh uuid; l jsonb; gid uuid; q bigint; cur bigint; at timestamptz;
  sign int; unknown text[] := '{}'; n int := 0; neg jsonb := '[]';
begin
  p := kasa_require(array['admin', 'cashier', 'storekeeper', 'shop']);
  if did is null then raise exception 'Документ без id' using errcode = '22023'; end if;
  if exists (select 1 from kasa_documents where id = did) then
    return jsonb_build_object('id', did, 'duplicate', true);
  end if;
  wh := coalesce((doc->>'warehouse_id')::uuid, p.warehouse_id);
  if wh is null then raise exception 'Не вказано склад, і в профілі немає точки' using errcode = '22023'; end if;
  at := coalesce((doc->>'created_at')::timestamptz, now());
  -- касу перевели на іншу точку (v5): чеки й документи, створені ще на попередній (офлайн-черга), лягають туди
  if p.role = 'cashier' and wh is distinct from p.warehouse_id
     and not (wh = p.prev_warehouse_id and (kind in ('SALE', 'RETURN') or at < p.warehouse_changed_at)) then
    raise exception 'Каса може проводити документи лише своєї точки' using errcode = '42501';
  end if;
  if p.role = 'shop' and kind <> 'ORDER' then
    raise exception 'Інтернет-магазин може створювати лише замовлення' using errcode = '42501';
  end if;
  to_wh := (doc->>'to_warehouse_id')::uuid;
  if kind = 'TRANSFER' and (to_wh is null or to_wh = wh) then
    raise exception 'Переміщення: потрібен інший склад призначення' using errcode = '22023';
  end if;
  sign := case kind when 'SUPPLY' then 1 when 'RETURN' then 1 when 'WRITEOFF' then -1 when 'SALE' then -1
                    when 'TRANSFER' then -1 when 'ORDER' then 0 else 0 end;

  insert into kasa_documents(id, kind, warehouse_id, to_warehouse_id, party, doc_no, external_id, total, lines, meta,
                             created_at, author, device)
  values (did, kind, wh, to_wh, nullif(doc->>'party', ''), nullif(doc->>'doc_no', ''), nullif(doc->>'external_id', ''),
          (doc->>'total')::bigint, coalesce(doc->'lines', '[]'), coalesce(doc->'meta', '{}'), at, p.user_id,
          nullif(doc->>'device', ''));

  for l in select * from jsonb_array_elements(coalesce(doc->'lines', '[]')) loop
    select id into gid from kasa_goods where code = trim(l->>'code');
    if gid is null then
      if coalesce(trim(l->>'code'), '') = '' then unknown := unknown || coalesce(l->>'name', '?'); continue; end if;
      -- товару ще немає в базі (створили офлайн або на іншій касі) — заводимо з того, що прийшло в рядку.
      -- Документ не відхиляємо: чек уже фіскалізовано, а черга каси не повинна застрягти.
      insert into kasa_goods(code, name, price, is_weight, updated_by)
      values (trim(l->>'code'), coalesce(nullif(l->>'name', ''), 'Товар ' || trim(l->>'code')),
              coalesce((l->>'price')::bigint, 0), coalesce((l->>'is_weight')::boolean, false), p.user_id)
      on conflict (code) do nothing;
      select id into gid from kasa_goods where code = trim(l->>'code');
    end if;
    q := (l->>'qty')::bigint;
    if kind = 'INVENTORY' then                 -- фактичний залишок → рух на різницю (рахує сервер, без гонок)
      select qty into cur from kasa_stock where warehouse_id = wh and good_id = gid for update;
      q := q - coalesce(cur, 0);
    else
      q := q * sign;
    end if;
    if q <> 0 then
      insert into kasa_movements(document_id, good_id, warehouse_id, qty, cost, price, created_at)
      values (did, gid, wh, q, (l->>'cost')::bigint, (l->>'price')::bigint, at);
      insert into kasa_stock(warehouse_id, good_id, qty) values (wh, gid, q)
      on conflict (warehouse_id, good_id) do update set qty = kasa_stock.qty + excluded.qty, updated_at = now();
      if kind = 'TRANSFER' then
        insert into kasa_movements(document_id, good_id, warehouse_id, qty, cost, price, created_at)
        values (did, gid, to_wh, -q, (l->>'cost')::bigint, (l->>'price')::bigint, at);
        insert into kasa_stock(warehouse_id, good_id, qty) values (to_wh, gid, -q)
        on conflict (warehouse_id, good_id) do update set qty = kasa_stock.qty + excluded.qty, updated_at = now();
      end if;
    end if;
    if kind = 'SUPPLY' and (l->>'cost') is not null then   -- остання собівартість і постачальник — у картку
      update kasa_goods set cost = (l->>'cost')::bigint, supplier = coalesce(nullif(doc->>'party', ''), supplier),
                            updated_at = now() where id = gid;
    end if;
    n := n + 1;
  end loop;
  if array_length(unknown, 1) > 0 then
    raise exception 'Рядки без коду товару: %', array_to_string(unknown, ', ')
      using errcode = '22023';
  end if;
  -- v6: товари документа, що пішли в мінус (чек уже фіскалізовано — не відхиляємо, а позначаємо розбіжність)
  if sign < 0 or kind = 'INVENTORY' then
    select coalesce(jsonb_agg(jsonb_build_object('code', g.code, 'name', g.name, 'qty', s.qty) order by g.name), '[]')
      into neg
      from kasa_stock s join kasa_goods g on g.id = s.good_id
     where s.warehouse_id = wh and s.qty < 0
       and s.good_id in (select m.good_id from kasa_movements m where m.document_id = did);
    if jsonb_array_length(neg) > 0 then
      update kasa_documents set meta = meta || jsonb_build_object('negative', neg) where id = did;
    end if;
  end if;
  return jsonb_build_object('id', did, 'duplicate', false, 'lines', n, 'server_time', now(), 'negative', neg);
end $$;

-- забрати зміни: товари, ціни точки й залишки, змінені після since (null — усе)
create or replace function kasa_pull(since timestamptz default null, warehouse uuid default null) returns jsonb
language plpgsql stable security definer set search_path = public as $$
declare p kasa_profiles; wh uuid;
begin
  p := kasa_require(array['admin', 'cashier', 'storekeeper', 'shop']);
  wh := coalesce(warehouse, p.warehouse_id);
  if p.role = 'cashier' and wh is distinct from p.warehouse_id then
    raise exception 'Каса бачить залишки лише своєї точки' using errcode = '42501';
  end if;
  return jsonb_build_object(
    'server_time', now(),
    'warehouse_id', wh,
    'goods', (select coalesce(jsonb_agg((to_jsonb(g) - 'updated_by') || jsonb_build_object('wh_price', pr.price) order by g.code), '[]')
              from kasa_goods g left join kasa_prices pr on pr.good_id = g.id and pr.warehouse_id = wh
              where since is null or g.updated_at > since or pr.updated_at > since),
    'prices', (select coalesce(jsonb_agg(jsonb_build_object('code', g.code, 'price', pr.price)), '[]')
               from kasa_prices pr join kasa_goods g on g.id = pr.good_id
               where pr.warehouse_id = wh and (since is null or pr.updated_at > since)),
    'stock', (select coalesce(jsonb_agg(jsonb_build_object('code', g.code, 'qty', s.qty)), '[]')
              from kasa_stock s join kasa_goods g on g.id = s.good_id
              where s.warehouse_id = wh and (since is null or s.updated_at > since)));
end $$;

-- ============================================================================
--  v2: клієнт складу й вхідні документи каси
-- ============================================================================
alter table kasa_documents add column if not exists seq bigserial;   -- порядок проведення (для догрузки каси)
create index if not exists kasa_documents_seq on kasa_documents(seq);

-- чи може користувач бачити склад: адмін і склад — усі, каса — свою точку
create or replace function kasa_can_see(p kasa_profiles, wh uuid) returns boolean
language sql immutable as $$
  select p.role in ('admin', 'storekeeper') or (p.role = 'cashier' and wh = p.warehouse_id)
$$;

-- залишки складу: усі товари (і ті, яких там немає — qty 0), а також сума по всіх складах
create or replace function kasa_list_stock(warehouse uuid default null) returns jsonb
language plpgsql stable security definer set search_path = public as $$
declare p kasa_profiles; wh uuid;
begin
  p := kasa_require(array['admin', 'cashier', 'storekeeper']);
  wh := coalesce(warehouse, p.warehouse_id);
  if not kasa_can_see(p, wh) then raise exception 'Немає доступу до цього складу' using errcode = '42501'; end if;
  return (select coalesce(jsonb_agg(jsonb_build_object(
      'id', g.id, 'code', g.code, 'name', g.name, 'barcodes', g.barcodes, 'is_weight', g.is_weight, 'price', g.price,
      'cost', g.cost, 'supplier', g.supplier, 'group_name', g.group_name, 'track_stock', g.track_stock,
      'uktzed', g.uktzed, 'tax_codes', g.tax_codes, 'updated_at', g.updated_at,
      'qty', coalesce(s.qty, 0), 'total_qty', coalesce(t.qty, 0), 'wh_price', pr.price) order by g.name), '[]')
    from kasa_goods g
    left join kasa_stock s on s.good_id = g.id and s.warehouse_id = wh
    left join kasa_prices pr on pr.good_id = g.id and pr.warehouse_id = wh
    left join (select good_id, sum(qty) as qty from kasa_stock group by good_id) t on t.good_id = g.id
    where not g.deleted);
end $$;

-- журнал документів складу (і тих, де він — склад призначення)
create or replace function kasa_list_documents(warehouse uuid default null, kinds text[] default null,
                                               date_from date default null, date_to date default null,
                                               party text default null, lim int default 300) returns jsonb
language plpgsql stable security definer set search_path = public as $$
declare p kasa_profiles; wh uuid;
begin
  p := kasa_require(array['admin', 'cashier', 'storekeeper']);
  wh := coalesce(warehouse, p.warehouse_id);
  if not kasa_can_see(p, wh) then raise exception 'Немає доступу до цього складу' using errcode = '42501'; end if;
  return (select coalesce(jsonb_agg(x order by x->>'created_at' desc), '[]') from (
    select jsonb_build_object('id', d.id, 'seq', d.seq, 'kind', d.kind, 'status', d.status, 'party', d.party,
             'doc_no', d.doc_no, 'external_id', d.external_id, 'total', d.total, 'lines', d.lines,
             'created_at', d.created_at, 'posted_at', d.posted_at, 'meta', d.meta,
             'warehouse_id', d.warehouse_id, 'warehouse', w.name, 'to_warehouse_id', d.to_warehouse_id, 'to_warehouse', tw.name,
             'author', coalesce(pr.name, ''), 'incoming', d.to_warehouse_id = wh) as x
    from kasa_documents d
    join kasa_warehouses w on w.id = d.warehouse_id
    left join kasa_warehouses tw on tw.id = d.to_warehouse_id
    left join kasa_profiles pr on pr.user_id = d.author
    where (d.warehouse_id = wh or d.to_warehouse_id = wh)
      and (kinds is null or d.kind = any(kinds))
      and (date_from is null or d.created_at >= date_from)
      and (date_to is null or d.created_at < date_to + 1)
      and (kasa_list_documents.party is null or kasa_list_documents.party = ''
           or d.party ilike '%' || kasa_list_documents.party || '%')
    order by d.created_at desc limit greatest(1, least(coalesce(lim, 300), 2000))) q);
end $$;

-- рух товару по складу
create or replace function kasa_good_history(code text, warehouse uuid default null, lim int default 200) returns jsonb
language plpgsql stable security definer set search_path = public as $$
declare p kasa_profiles; wh uuid; gid uuid;
begin
  p := kasa_require(array['admin', 'cashier', 'storekeeper']);
  wh := coalesce(warehouse, p.warehouse_id);
  if not kasa_can_see(p, wh) then raise exception 'Немає доступу до цього складу' using errcode = '42501'; end if;
  select id into gid from kasa_goods g where g.code = trim(kasa_good_history.code);
  return (select coalesce(jsonb_agg(jsonb_build_object('created_at', m.created_at, 'qty', m.qty, 'cost', m.cost,
             'price', m.price, 'kind', d.kind, 'party', d.party, 'doc_no', d.doc_no, 'document_id', d.id,
             'author', coalesce(pr.name, '')) order by m.created_at desc, m.id desc), '[]')
    from (select * from kasa_movements where good_id = gid and warehouse_id = wh
          order by created_at desc, id desc limit greatest(1, least(coalesce(lim, 200), 2000))) m
    join kasa_documents d on d.id = m.document_id
    left join kasa_profiles pr on pr.user_id = d.author);
end $$;

-- вхідні для каси: документи інших користувачів (склад, адмін), що змінили залишок її точки — після seq
create or replace function kasa_inbox(after bigint default 0, lim int default 100) returns jsonb
language plpgsql stable security definer set search_path = public as $$
declare p kasa_profiles;
begin
  p := kasa_require(array['cashier', 'admin', 'storekeeper']);
  if p.warehouse_id is null then return '[]'; end if;
  return (select coalesce(jsonb_agg(x order by (x->>'seq')::bigint), '[]') from (
    select jsonb_build_object('seq', d.seq, 'id', d.id, 'kind', d.kind, 'party', d.party, 'doc_no', d.doc_no,
             'created_at', d.created_at, 'warehouse', w.name, 'to_warehouse', tw.name, 'author', coalesce(pr.name, ''),
             'lines', (select jsonb_agg(jsonb_build_object('code', g.code, 'name', g.name, 'is_weight', g.is_weight,
                                                           'qty', m.qty, 'cost', m.cost) order by g.name)
                       from kasa_movements m join kasa_goods g on g.id = m.good_id
                       where m.document_id = d.id and m.warehouse_id = p.warehouse_id)) as x
    from kasa_documents d
    join kasa_warehouses w on w.id = d.warehouse_id
    left join kasa_warehouses tw on tw.id = d.to_warehouse_id
    left join kasa_profiles pr on pr.user_id = d.author
    where d.seq > coalesce(after, 0) and d.author is distinct from p.user_id and d.status = 'posted'
      and exists (select 1 from kasa_movements m where m.document_id = d.id and m.warehouse_id = p.warehouse_id)
    order by d.seq limit greatest(1, least(coalesce(lim, 100), 500))) q);
end $$;

revoke all on function kasa_list_stock(uuid) from public, anon;
revoke all on function kasa_list_documents(uuid, text[], date, date, text, int) from public, anon;
revoke all on function kasa_good_history(text, uuid, int) from public, anon;
revoke all on function kasa_inbox(bigint, int) from public, anon;
grant execute on function kasa_list_stock(uuid) to authenticated;
grant execute on function kasa_list_documents(uuid, text[], date, date, text, int) to authenticated;
grant execute on function kasa_good_history(text, uuid, int) to authenticated;
grant execute on function kasa_inbox(bigint, int) to authenticated;

-- ============================================================================
--  v3: редагування картки товару (склад / адміністратор) і ціна на окремій точці
-- ============================================================================
-- good: {id, code, name, barcodes[], uktzed, is_weight, price, group_name, cost, supplier, track_stock, deleted,
--        warehouse_id + wh_price (ціна на цій точці; null — як базова)}
create or replace function kasa_update_good(good jsonb) returns jsonb
language plpgsql security definer set search_path = public as $$
declare p kasa_profiles; gid uuid := (good->>'id')::uuid; newcode text := trim(good->>'code'); dup text; wh uuid;
begin
  p := kasa_require(array['admin', 'storekeeper']);
  if gid is null or not exists (select 1 from kasa_goods where id = gid) then
    raise exception 'Товар не знайдено' using errcode = '22023';
  end if;
  if coalesce(newcode, '') = '' or coalesce(trim(good->>'name'), '') = '' then
    raise exception 'Потрібні код і назва' using errcode = '22023';
  end if;
  select name into dup from kasa_goods where code = newcode and id <> gid;
  if dup is not null then raise exception 'Код % уже має товар «%»', newcode, dup using errcode = '22023'; end if;
  select g2.name into dup from kasa_goods g2
   where g2.id <> gid and not g2.deleted and g2.barcodes && coalesce((select array_agg(x) from jsonb_array_elements_text(good->'barcodes') x where x <> ''), '{}')
   limit 1;
  if dup is not null then raise exception 'Штрихкод уже має товар «%»', dup using errcode = '22023'; end if;
  if coalesce(good->>'group_name', '') <> '' then
    insert into kasa_groups(name) values (good->>'group_name') on conflict (name) do nothing;
  end if;
  update kasa_goods set
    code = newcode, name = trim(good->>'name'),
    barcodes = coalesce((select array_agg(distinct x) from jsonb_array_elements_text(good->'barcodes') x where x <> ''), '{}'),
    uktzed = nullif(good->>'uktzed', ''), is_weight = coalesce((good->>'is_weight')::boolean, is_weight),
    price = coalesce((good->>'price')::bigint, price), group_name = nullif(good->>'group_name', ''),
    cost = (good->>'cost')::bigint, supplier = nullif(good->>'supplier', ''),
    track_stock = coalesce((good->>'track_stock')::boolean, track_stock),
    deleted = coalesce((good->>'deleted')::boolean, deleted), updated_at = now(), updated_by = p.user_id
  where id = gid;
  wh := (good->>'warehouse_id')::uuid;
  if wh is not null and good ? 'wh_price' then
    if (good->>'wh_price') is null then
      delete from kasa_prices where good_id = gid and warehouse_id = wh;
    else
      insert into kasa_prices(good_id, warehouse_id, price) values (gid, wh, (good->>'wh_price')::bigint)
      on conflict (good_id, warehouse_id) do update set price = excluded.price, updated_at = now();
    end if;
  end if;
  return jsonb_build_object('id', gid, 'saved', true, 'server_time', now());
end $$;
revoke all on function kasa_update_good(jsonb) from public, anon;
grant execute on function kasa_update_good(jsonb) to authenticated;

-- ============================================================================
--  v5: склади й точки, прив'язка кас (склад / адміністратор)
--  Користувача (email + пароль) створюють у Supabase → Authentication → Users; далі все — у клієнті складу.
-- ============================================================================
-- склади й точки — усі, разом із вимкненими; скільки користувачів прив'язано й позицій із залишком
create or replace function kasa_list_warehouses() returns jsonb
language plpgsql stable security definer set search_path = public as $$
begin
  perform kasa_require(array['admin', 'storekeeper']);
  return (select coalesce(jsonb_agg(jsonb_build_object(
      'id', w.id, 'name', w.name, 'kind', w.kind, 'fiscal_number', w.fiscal_number, 'active', w.active,
      'created_at', w.created_at,
      'users', (select count(*) from kasa_profiles p where p.warehouse_id = w.id),
      'positions', (select count(*) from kasa_stock s where s.warehouse_id = w.id and s.qty <> 0))
    order by not w.active, w.name), '[]') from kasa_warehouses w);
end $$;

-- створити (без id) або змінити склад / точку: {id?, name, kind, fiscal_number?, active?}
create or replace function kasa_save_warehouse(w jsonb) returns jsonb
language plpgsql security definer set search_path = public as $$
declare
  wid uuid := nullif(w->>'id', '')::uuid; nm text := trim(coalesce(w->>'name', ''));
  k text := coalesce(nullif(w->>'kind', ''), 'store'); act boolean := coalesce((w->>'active')::boolean, true);
  fn text := nullif(trim(coalesce(w->>'fiscal_number', '')), ''); dup text; n int;
begin
  perform kasa_require(array['admin', 'storekeeper']);
  if nm = '' or length(nm) > 100 then raise exception 'Назва складу — від 1 до 100 символів' using errcode = '22023'; end if;
  if k not in ('store', 'warehouse', 'online') then raise exception 'Невідомий тип складу: %', k using errcode = '22023'; end if;
  select name into dup from kasa_warehouses where lower(name) = lower(nm) and id is distinct from wid;
  if dup is not null then raise exception 'Склад «%» уже є', dup using errcode = '22023'; end if;
  if wid is null then
    insert into kasa_warehouses(name, kind, fiscal_number, active) values (nm, k, fn, act) returning id into wid;
    return jsonb_build_object('id', wid, 'created', true);
  end if;
  if not exists (select 1 from kasa_warehouses where id = wid) then
    raise exception 'Склад не знайдено' using errcode = '22023';
  end if;
  if not act then
    select count(*) into n from kasa_profiles where warehouse_id = wid;
    if n > 0 then
      raise exception 'До складу прив''язано користувачів: % — спершу переведіть їх на інший склад', n using errcode = '22023';
    end if;
  end if;
  update kasa_warehouses set name = nm, kind = k, fiscal_number = fn, active = act where id = wid;
  return jsonb_build_object('id', wid, 'created', false);
end $$;

-- користувачі бази: усі з Authentication (і ті, що ще без профілю) — роль, точка, останній вхід
create or replace function kasa_list_users() returns jsonb
language plpgsql stable security definer set search_path = public as $$
begin
  perform kasa_require(array['admin', 'storekeeper']);
  return (select coalesce(jsonb_agg(jsonb_build_object(
      'user_id', u.id, 'email', u.email, 'role', p.role, 'name', p.name, 'warehouse_id', p.warehouse_id,
      'warehouse', w.name, 'warehouse_changed_at', p.warehouse_changed_at,
      'last_sign_in_at', to_jsonb(u)->'last_sign_in_at')
    order by p.role is null, p.role, coalesce(p.name, u.email::text)), '[]')
    from auth.users u
    left join kasa_profiles p on p.user_id = u.id
    left join kasa_warehouses w on w.id = p.warehouse_id);
end $$;

-- роль і точка користувача: {user_id, role, warehouse_id, name}; role порожня — забрати доступ (видалити профіль).
-- Склад (storekeeper) керує лише касами: призначає роль cashier і точку; адміністратор — усім, крім своєї ролі.
create or replace function kasa_save_profile(prof jsonb) returns jsonb
language plpgsql security definer set search_path = public as $$
declare
  me kasa_profiles; cur kasa_profiles; uid uuid := nullif(prof->>'user_id', '')::uuid; r text := nullif(prof->>'role', '');
  wid uuid := nullif(prof->>'warehouse_id', '')::uuid; nm text := nullif(trim(coalesce(prof->>'name', '')), '');
begin
  me := kasa_require(array['admin', 'storekeeper']);
  if uid is null or not exists (select 1 from auth.users where id = uid) then
    raise exception 'Користувача не знайдено' using errcode = '22023';
  end if;
  select * into cur from kasa_profiles where user_id = uid;
  if uid = me.user_id and r is distinct from me.role then
    raise exception 'Свою роль змінити не можна' using errcode = '42501';
  end if;
  if me.role = 'storekeeper' and ((cur.user_id is not null and cur.role <> 'cashier' and uid <> me.user_id)
                                  or (r is not null and r <> 'cashier' and uid <> me.user_id)) then
    raise exception 'Склад може керувати лише касами (роль «каса»)' using errcode = '42501';
  end if;
  if r is null then
    delete from kasa_profiles where user_id = uid;
    return jsonb_build_object('user_id', uid, 'removed', true);
  end if;
  if r not in ('admin', 'cashier', 'storekeeper', 'shop') then
    raise exception 'Невідома роль: %', r using errcode = '22023';
  end if;
  if r = 'cashier' and wid is null then raise exception 'Касі потрібна точка' using errcode = '22023'; end if;
  if wid is not null and not exists (select 1 from kasa_warehouses where id = wid and active) then
    raise exception 'Склад не знайдено або його вимкнено' using errcode = '22023';
  end if;
  insert into kasa_profiles as k (user_id, role, warehouse_id, name) values (uid, r, wid, nm)
  on conflict (user_id) do update set
    role = excluded.role, name = excluded.name, warehouse_id = excluded.warehouse_id,
    prev_warehouse_id = case when k.warehouse_id is distinct from excluded.warehouse_id then k.warehouse_id
                             else k.prev_warehouse_id end,
    warehouse_changed_at = case when k.warehouse_id is distinct from excluded.warehouse_id then now()
                                else k.warehouse_changed_at end;
  return jsonb_build_object('user_id', uid, 'removed', false,
                            'moved', cur.user_id is not null and cur.warehouse_id is distinct from wid);
end $$;

revoke all on function kasa_list_warehouses() from public, anon;
revoke all on function kasa_save_warehouse(jsonb) from public, anon;
revoke all on function kasa_list_users() from public, anon;
revoke all on function kasa_save_profile(jsonb) from public, anon;
grant execute on function kasa_list_warehouses() to authenticated;
grant execute on function kasa_save_warehouse(jsonb) to authenticated;
grant execute on function kasa_list_users() to authenticated;
grant execute on function kasa_save_profile(jsonb) to authenticated;

-- ============================================================================
--  v6: залишок точки перед чеком (лише товари кошика — легкий запит)
-- ============================================================================
create or replace function kasa_stock_of(codes text[]) returns jsonb
language plpgsql stable security definer set search_path = public as $$
declare p kasa_profiles;
begin
  p := kasa_require(array['admin', 'cashier', 'storekeeper']);
  if p.warehouse_id is null then raise exception 'У профілі немає точки' using errcode = '22023'; end if;
  return (select coalesce(jsonb_agg(jsonb_build_object('code', g.code, 'qty', coalesce(s.qty, 0))), '[]')
            from kasa_goods g
            left join kasa_stock s on s.good_id = g.id and s.warehouse_id = p.warehouse_id
           where g.code = any(codes) and g.track_stock and not g.deleted);
end $$;
revoke all on function kasa_stock_of(text[]) from public, anon;
grant execute on function kasa_stock_of(text[]) to authenticated;

-- доступ до функцій: лише вхід користувача (не анонімний ключ)
revoke all on function kasa_whoami() from public, anon;
revoke all on function kasa_upsert_goods(jsonb) from public, anon;
revoke all on function kasa_post_document(jsonb) from public, anon;
revoke all on function kasa_pull(timestamptz, uuid) from public, anon;
revoke all on function kasa_require(text[]) from public, anon;
grant execute on function kasa_whoami() to authenticated;
grant execute on function kasa_upsert_goods(jsonb) to authenticated;
grant execute on function kasa_post_document(jsonb) to authenticated;
grant execute on function kasa_pull(timestamptz, uuid) to authenticated;
grant execute on function kasa_me() to authenticated;
grant select on kasa_warehouses, kasa_profiles, kasa_groups, kasa_goods, kasa_prices, kasa_documents, kasa_movements, kasa_stock
  to authenticated;
