-- ============================================================================
--  Точки й користувачі хмарної бази — приклад. Виконати в Supabase → SQL Editor ПІСЛЯ supabase_schema.sql.
--
--  1) Authentication → Users → Add user → Create new user: email + пароль для кожної каси
--     (і для складу / адміністратора). Позначте «Auto Confirm User».
--  2) Замініть нижче назви точок і email-и на свої та виконайте.
-- ============================================================================

-- точки й склади
insert into kasa_warehouses (name, kind, fiscal_number) values
  ('Магазин 1', 'store', null),          -- kind: store (точка з касою) / warehouse (склад) / online (інтернет-магазин)
  ('Склад', 'warehouse', null)
on conflict do nothing;

-- профілі: хто є хто. role: cashier (каса точки) / storekeeper (склад) / admin / shop (інтернет-магазин)
insert into kasa_profiles (user_id, role, warehouse_id, name)
select u.id, x.role, w.id, x.name
from (values
        ('kasa1@example.com', 'cashier', 'Магазин 1', 'Каса 1'),
        ('sklad@example.com', 'storekeeper', 'Склад', 'Комірник')
     ) as x(email, role, warehouse, name)
join auth.users u on u.email = x.email
left join kasa_warehouses w on w.name = x.warehouse
on conflict (user_id) do update set role = excluded.role, warehouse_id = excluded.warehouse_id, name = excluded.name;

-- перевірка
select u.email, p.role, w.name as warehouse from kasa_profiles p
join auth.users u on u.id = p.user_id left join kasa_warehouses w on w.id = p.warehouse_id;
