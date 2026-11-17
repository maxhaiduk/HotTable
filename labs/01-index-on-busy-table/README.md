# Лаба 1. Індекс на великій таблиці під навантаженням

<!-- terminal -->
English: [README.en.md](README.en.md)
<!-- /terminal -->

> Одна SQL-команда, яка на стенді з тисячею рядків виконується за мілісекунди, на проді зупиняє
> оплати на пів хвилини. Чому так, і як зробити ту саму команду безпечною?

У `orders` 20 млн рядків (2,2 ГБ), щосекунди ~200 записів і ~200 читань. Продакт просить ендпоінт
«останні замовлення клієнта». Ось його запит:

```sql
EXPLAIN (ANALYZE, BUFFERS) SELECT id, status, amount, created_at FROM orders
WHERE customer_id = 42 ORDER BY created_at DESC LIMIT 20;
```

Зараз це `Seq Scan` по всій таблиці, ~1,5 с на виклик. Потрібен індекс. Завдання — додати його
так, щоб ніхто цього не помітив.

**Перш ніж почати**, запиши, як відповів би на співбесіді: «Як додати індекс на таблицю з 20 млн
рядків, у яку постійно пишуть?» 3–5 речень, не підглядаючи. Наприкінці лаби порівняєш.

**Критерій успіху.** Його перевіряє `check.py`, здаєш наприкінці кроку 2:
- на primary і репліці є валідний індекс, запит вище йде через нього без окремого сортування, і
  невалідних індексів немає;
- індекс збудовано під навантаженням: прогін навантаження почався до побудови і тривав до її
  кінця;
- за весь прогін записи без помилок, і жоден запис не чекав 10 с чи довше (`write err = 0`,
  `write max < 10s`).

**Підготовка.** Запусти навантаження і запам'ятай, як виглядає норма: write p99, час `lookup`
(це запит ендпоінту, навантаження виконує його кожні 3 с) і відставання репліки.

Перед кожним експериментом запиши прогноз, потім перевір.

## Крок 1. Звичайний `CREATE INDEX`

**Прогноз.** Побудова займе ~30 с. Що за цей час буде із записами? А з читаннями?

**Зроби.**

```sql
\timing on
CREATE INDEX orders_customer_created_idx ON orders (customer_id, created_at);
```

**Питання.**
1. Що відбувалося із записами й читаннями, поки йшла побудова?
2. Який lock тримала твоя сесія на `orders`, і чому він зупиняє записи, але не читання?

<details><summary>Розбір</summary>

Записи стояли, читання йшли. `CREATE INDEX` тримає `ShareLock` усю побудову: він конфліктує з
`RowExclusiveLock` записів, але не з `AccessShareLock` читань. У моєму прогоні за 28 с побудови не
пройшов жоден запис, а lookup став 1 мс замість 1,3 с.
</details>

Прибери індекс:

```sql
DROP INDEX orders_customer_created_idx;
```

<details><summary>Чим на проді небезпечний <code>DROP INDEX</code></summary>

`AccessExclusiveLock` конфліктує навіть із SELECT. Якщо таблицю тримає довга транзакція, drop
стане в чергу, а за ним усі нові запити (лаба 2). На проді — `DROP INDEX CONCURRENTLY`.
</details>

## Крок 2. Не блокуючи записи

PostgreSQL уміє будувати індекс, не зупиняючи записи. Як саме, описано в
[CREATE INDEX → Building Indexes Concurrently](https://www.postgresql.org/docs/17/sql-createindex.html#SQL-CREATEINDEX-CONCURRENTLY).

**Прогноз.** Побудова буде швидшою чи повільнішою, ніж на кроці 1? Чи відчують її записи?

**Зроби.** Збудуй той самий індекс (те саме ім'я, ті самі колонки) так, як описано в документації.

**Питання.**
1. Чому побудова довша, ніж на кроці 1? Подивись, через які фази вона проходить.
2. **Загадка:** блокувань немає, а `write p99` росте. Що гальмує записи? Подивись, на що вони
   чекають.

<details><summary>Розбір</summary>

Повільніше, але записи йдуть. `CREATE INDEX CONCURRENTLY` (CIC) бере `ShareUpdateExclusiveLock`,
що не конфліктує із записами, зате проходить таблицю двічі (побудова, потім дописування змінених
рядків) і між фазами чекає старіші транзакції. Поки він працює, індекс уже існує з
`indisvalid = f`.

**Розгадка:** записи чекають диск, а не блокування. Побудова пише у WAL ~600 МБ, а commit запису
чекає, поки його WAL ляже на диск (`IO:WalSync`, `LWLock:WALWrite`). Найдовша пауза запису —
1,5 с проти 28 с на кроці 1. Репліка лише програє WAL: відставання менше секунди.
</details>

Прибери індекс:

```sql
DROP INDEX CONCURRENTLY orders_customer_created_idx;
```

Здається, задачу розв'язано. Але на проді CIC ламається у трьох місцях.

### 2.1. Пастка: міграція в транзакції

*Інцидент: міграція з CIC падає одразу, не почавши будувати.*

Doctrine Migrations за замовчуванням виконує міграцію в транзакції.

**Зроби.** Відтвори це:

```sql
BEGIN;
CREATE INDEX CONCURRENTLY orders_customer_created_idx ON orders (customer_id, created_at);
ROLLBACK;
```

**Питання.** Що сталося, і як написати таку міграцію в Doctrine?

<details><summary>Розбір</summary>

`ERROR: CREATE INDEX CONCURRENTLY cannot run inside a transaction block`: CIC сам комітить між
фазами. У Doctrine міграція оголошує `isTransactional(): bool { return false; }` і містить лише
цю команду, а `down()` — `DROP INDEX CONCURRENTLY`.
</details>

### 2.2. Пастка: забута транзакція

*Інцидент: деплой висить, і ніхто не розуміє чому.*

Друга сесія psql відкриє транзакцію, прочитає з `orders` і замовкне, як завислий процес або psql
колеги, відкритий з обіду.

**Прогноз.** Транзакція нічого не змінює, лише читає. Чи завадить вона CIC?

**Зроби.**
1. В іншій сесії psql відкрий забуту транзакцію. Enter поки не тисни:
   ```sql
   \i labs/01-index-on-busy-table/forgotten_tx.sql
   ```
2. У першій сесії запусти CIC:
   ```sql
   CREATE INDEX CONCURRENTLY orders_customer_created_idx ON orders (customer_id, created_at);
   ```
3. Почекай хвилину й натисни Enter у другій сесії.

**Питання.**
1. На якій фазі стояла побудова, і на кого вона чекала?
2. Як знайти такого винуватця на проді?

<details><summary>Розбір</summary>

Завадить. Побудова стоїть у фазі `waiting for old snapshots` і чекає `Lock:virtualxid` від
забутої транзакції: наприкінці CIC чекає всі старіші транзакції. Записи йдуть, але міграція й
деплой висять: у моєму прогоні 66 с замість 30, рівно до Enter.

Винуватця видно в `pg_stat_activity`:

```sql
SELECT pid, application_name, state, now() - xact_start AS in_tx, query
FROM pg_stat_activity
WHERE xact_start < now() - interval '5 minutes'
ORDER BY xact_start;
```

Далі `pg_cancel_backend(pid)`, `pg_terminate_backend(pid)` або дочекатися. Профілактика:
`idle_in_transaction_session_timeout` і перевірка довгих транзакцій до старту. `lock_timeout` не
рятує: з ним CIC упав через 34 с і лишив недобудований індекс.
</details>

### 2.3. Пастка: недобудований індекс

*Інцидент: міграція зелена, а ендпоінт так само повільний.*

**Прогноз.** Що лишиться після перерваного CIC: нічого, половина індексу чи щось інше?

**Зроби.**
1. Прибери індекс, збудований на 2.2:
   ```sql
   DROP INDEX CONCURRENTLY orders_customer_created_idx;
   ```
2. Запусти CIC (команда з 2.2) і через ~20 с перерви його Ctrl+C, як буває, коли деплой падає по
   таймауту.
3. Подивись, що лишилось: `\d orders`.
4. Повтори міграцію так, як її часто пишуть, «щоб не падала, якщо індекс уже є»:
   ```sql
   CREATE INDEX CONCURRENTLY IF NOT EXISTS orders_customer_created_idx ON orders (customer_id, created_at);
   ```

**Питання.**
1. Що лишилось після переривання, і чи допоміг `IF NOT EXISTS`?
2. Як це прибрати й збудувати індекс правильно?

<details><summary>Розбір</summary>

Лишився індекс `INVALID`. Якщо CIC перервали після першого проходу, записи його оновлюють, а
запити не використовують. `IF NOT EXISTS` перевіряє лише ім'я: `NOTICE: … already exists,
skipping`, міграція зелена, lookup так само через `Seq Scan`.

Виправлення: `DROP INDEX CONCURRENTLY` і CIC ще раз, або `REINDEX INDEX CONCURRENTLY`.
</details>

### Залік

Збери все з кроку 2 в одну процедуру, як для проду.

**Зроби.**
1. Прибери з `orders` усі індекси, крім `orders_pkey`. Що є, покаже `\d orders`; прибирай через
   `DROP INDEX CONCURRENTLY`.
2. Перезапусти навантаження: перевірка дивиться лише на останній прогін.
3. Збудуй індекс `(customer_id, created_at)` так, як зробив би на проді.
4. Дочекайся кінця побудови й запусти перевірку.

Наївний шлях не пройде: перевірка бачить не лише індекс, а й те, як почувались записи, поки ти
його будував.

## Крок 3. Без CONCURRENTLY

CIC не підходить, коли таблиця партиціонована, коли інструмент міграцій виконує все в транзакції
або коли довгі транзакції не дають йому закінчити. Що тоді?

Спершу прибери індекс із заліку:

```sql
DROP INDEX CONCURRENTLY orders_customer_created_idx;
```

### 3.1. Вікно: коротша побудова

Звичайний `CREATE INDEX` зупиняє записи на весь час побудови. Цей час можна лише скоротити й
перенести туди, де записів мало.

**Прогноз.** Що дасть побудові в 16 разів більше пам'яті на сортування (64 МБ → 1 ГБ) і два
процеси замість одного?

**Зроби.** Зупини навантаження: це твоє «вікно». Збудуй і прибери індекс спершу з налаштуваннями
стенда, потім з більшими:

```sql
\timing on
CREATE INDEX orders_customer_created_idx ON orders (customer_id, created_at);
DROP INDEX orders_customer_created_idx;

SET maintenance_work_mem = '1GB';
SET max_parallel_maintenance_workers = 2;
CREATE INDEX orders_customer_created_idx ON orders (customer_id, created_at);
DROP INDEX orders_customer_created_idx;
RESET maintenance_work_mem;
RESET max_parallel_maintenance_workers;
```

**Питання.** Що дала пам'ять, а що паралельність? Чого чекати на сервері з 16 ядрами?

<details><summary>Розбір</summary>

У моєму прогоні без навантаження:

| Налаштування | Побудова |
|---|---|
| стенд: 64 МБ, без паралельності | 19,1 с |
| `maintenance_work_mem = '1GB'` | 18,8 с |
| `1GB` + 2 паралельні процеси | 13,8 с (−28%) |

Пам'ять майже нічого не дала (файли сортування, ймовірно, і так лягли в кеш ОС; не міряно), а
паралельність на 16 ядрах дасть більше, ніж на 2 CPU стенда. Пауза записів однаково дорівнює
побудові: вікно робить її коротшою й запланованою, але не прибирає.
</details>

### 3.2. Вікно й забута транзакція

Друга сесія відкриє транзакцію, змінить одне замовлення і замовкне. Вона тримає на `orders` той
самий `RowExclusiveLock`, що й будь-який запис.

**Прогноз.** Скільки записів зупинить ця одна транзакція, якщо поруч запустити `CREATE INDEX`?

**Зроби.**
1. Запусти навантаження.
2. В іншій сесії psql відкрий забуту транзакцію. Enter поки не тисни:
   ```sql
   \i labs/01-index-on-busy-table/forgotten_write_tx.sql
   ```
3. У першій сесії запусти побудову, почекай ~10 с і перерви її Ctrl+C:
   ```sql
   CREATE INDEX orders_customer_created_idx ON orders (customer_id, created_at);
   ```
4. Повтори з обмеженням очікування:
   ```sql
   SET lock_timeout = '2s';
   CREATE INDEX orders_customer_created_idx ON orders (customer_id, created_at);
   ```
5. Натисни Enter у другій сесії.

**Питання.**
1. Чому записи стояли, хоча побудова навіть не почалась?
2. Що змінив `lock_timeout`?

<details><summary>Розбір</summary>

Зупинились усі записи, читання йшли: `CREATE INDEX` простояв у черзі 10 с, доки я його не
перервав. Він чекає `ShareLock` за `RowExclusiveLock` забутої транзакції, а нові записи стають за
ним, бо їхній `RowExclusiveLock` несумісний зі `ShareLock`, на який уже чекають. Це черга
блокувань, докладно — у лабі 2.

З `lock_timeout = '2s'` побудова впала через 2,0 с, записи стояли лише 2 с, і нічого не
лишилось: звичайний `CREATE INDEX` — одна транзакція. Так можна вчасно відступити й повторити
пізніше, але не обійтися без вікна.
</details>

### 3.3. Партиції: індекс частинами

28 секунд паузи на всю таблицю. А якщо таблиця складається з частин?

**Прогноз.** Звичайний `CREATE INDEX` на кожній партиції по черзі. Скільки стоятимуть записи?

**Зроби.**
1. Створи партиціоновану копію `orders` (~15 с): кожне четверте замовлення, партиція на рік.
   ```sql
   \i labs/01-index-on-busy-table/partitions.sql
   ```
2. Перезапусти навантаження. Тепер воно ще й пише нові замовлення в `orders_part`, тобто лише в
   партицію поточного року. У старі партиції ніхто не пише.
3. Спробуй очевидне:
   ```sql
   CREATE INDEX CONCURRENTLY orders_part_cust_idx ON orders_part (customer_id, created_at);
   ```
4. Створи індекс лише на батьківській таблиці:
   ```sql
   CREATE INDEX orders_part_cust_idx ON ONLY orders_part (customer_id, created_at);
   ```
5. Збудуй індекси старих партицій. Запит складає команди, `\gexec` виконує їх по черзі:
   ```sql
   SELECT format('CREATE INDEX %I ON %I (customer_id, created_at)', c.relname || '_cust_idx', c.relname)
   FROM pg_inherits AS i JOIN pg_class AS c ON c.oid = i.inhrelid
   WHERE i.inhparent = 'orders_part'::regclass
     AND c.relname <> 'orders_part_' || extract(year FROM now())
   ORDER BY c.relname \gexec
   ```
6. Збудуй індекс партиції поточного року:
   ```sql
   SELECT format('CREATE INDEX %I ON %I (customer_id, created_at)', c.relname || '_cust_idx', c.relname)
   FROM pg_class AS c
   WHERE c.relname = 'orders_part_' || extract(year FROM now()) \gexec
   ```
7. Приєднай індекси партицій до батьківського:
   ```sql
   SELECT format('ALTER INDEX orders_part_cust_idx ATTACH PARTITION %I', c.relname || '_cust_idx')
   FROM pg_inherits AS i JOIN pg_class AS c ON c.oid = i.inhrelid
   WHERE i.inhparent = 'orders_part'::regclass
   ORDER BY c.relname \gexec
   ```

**Питання.**
1. Скільки стояли записи в `orders_part`, поки будувались індекси старих партицій, а скільки — на
   партиції поточного року? Чому так мало?
2. Що змінилося б, якби в старі партиції теж писали, наприклад оновлювали старі замовлення?

<details><summary>Розбір</summary>

- **CIC:** `ERROR: cannot create index on partitioned table "orders_part" concurrently`.
- **Старі партиції:** 0,3–1,6 с кожна, записи в `orders_part` без затримок: `ShareLock` бере лише
  свою партицію.
- **Поточний рік:** 1,4 с паузи записів у `orders_part` проти 28 с для всієї таблиці.
- **`ATTACH PARTITION`:** ~1 мс; батьківський індекс стає валідним, щойно приєднано всі.

Якби писали і в старі партиції, кожна поводилась би як маленька `orders` на кроці 1.
</details>

Прибери копію (вона займає місце на диску) і перезапусти навантаження:

```sql
DROP TABLE orders_part;
DROP SEQUENCE orders_part_id_seq;
```

<details><summary>Ще два способи: тіньова таблиця і blue/green</summary>

**Тіньова таблиця** (gh-ost, pt-online-schema-change у MySQL, [pg-osc](https://github.com/shayonj/pg-osc)
у PostgreSQL): копія `orders` з індексом, тригер повторює в ній зміни, рядки копіюються батчами, а
в кінці таблиці міняють місцями. Ціна: удвічі більше місця, тригер на кожен запис, FK і
послідовності.

**Blue/green через логічну реплікацію:** індекс будують на новому кластері, потім перемикають
застосунок. Має сенс для великих змін, не для одного індексу.
</details>

## Що відповісти на інтерв'ю

Дістань відповідь, яку писав на початку, і напиши нову, не підглядаючи. Порівняй їх між собою і з
прикладом: що з'явилось, чого раніше не було?

<details><summary>Приклад відповіді</summary>

Звичайний `CREATE INDEX` тримає `ShareLock` усю побудову, і записи стоять хвилинами, тому беру
`CREATE INDEX CONCURRENTLY`. Він не блокує записи, але вантажить диск і WAL і не працює в
транзакції: у Doctrine це окрема міграція з `isTransactional(): false`.

Перед стартом шукаю довгі транзакції: CIC чекатиме на них у кінці. Перерваний CIC лишає `INVALID`
індекс, який `IF NOT EXISTS` мовчки пропустить, тому після міграції перевіряю `indisvalid` і
план запиту.

Якщо `CONCURRENTLY` не підходить: звичайний `CREATE INDEX` у вікні з `lock_timeout` і повтором;
на партиціях — частинами через `ON ONLY` і `ATTACH PARTITION`; для великих змін — тіньова таблиця
або blue/green.
</details>

## Для допитливих

Відповідей тут немає: стенд у тебе, перевір сам.

- Збудуй через CIC `UNIQUE`-індекс по `customer_id`, де повно дублікатів. На якій фазі він упаде,
  і що по собі лишить?
- Перервай CIC двічі: до кінця першого проходу і після. Чим відрізняються залишки, і за який із
  них платять записи?
- Поки CIC будується на primary, повторюй lookup на репліці. Коли репліка почне використовувати
  індекс?

## Документація

PostgreSQL 17, як на стенді:

- [CREATE INDEX → Building Indexes Concurrently](https://www.postgresql.org/docs/17/sql-createindex.html#SQL-CREATEINDEX-CONCURRENTLY)
- [Table-Level Locks](https://www.postgresql.org/docs/17/explicit-locking.html#LOCKING-TABLES): що з чим конфліктує
- [Progress Reporting → CREATE INDEX](https://www.postgresql.org/docs/17/progress-reporting.html#CREATE-INDEX-PROGRESS-REPORTING): фази побудови
- [`pg_stat_activity`](https://www.postgresql.org/docs/17/monitoring-stats.html#MONITORING-PG-STAT-ACTIVITY-VIEW),
  [wait events](https://www.postgresql.org/docs/17/monitoring-stats.html#WAIT-EVENT-TABLE),
  [`pg_locks`](https://www.postgresql.org/docs/17/view-pg-locks.html),
  [`pg_index`](https://www.postgresql.org/docs/17/catalog-pg-index.html)
- [Using EXPLAIN](https://www.postgresql.org/docs/17/using-explain.html)
- [REINDEX CONCURRENTLY](https://www.postgresql.org/docs/17/sql-reindex.html#SQL-REINDEX-CONCURRENTLY),
  [DROP INDEX](https://www.postgresql.org/docs/17/sql-dropindex.html)
- [Partition Maintenance](https://www.postgresql.org/docs/17/ddl-partitioning.html#DDL-PARTITIONING-DECLARATIVE-MAINTENANCE),
  [ALTER INDEX](https://www.postgresql.org/docs/17/sql-alterindex.html)
- [`maintenance_work_mem`](https://www.postgresql.org/docs/17/runtime-config-resource.html#GUC-MAINTENANCE-WORK-MEM),
  [`max_parallel_maintenance_workers`](https://www.postgresql.org/docs/17/runtime-config-resource.html#GUC-MAX-PARALLEL-MAINTENANCE-WORKERS)
- [`lock_timeout`](https://www.postgresql.org/docs/17/runtime-config-client.html#GUC-LOCK-TIMEOUT),
  [`idle_in_transaction_session_timeout`](https://www.postgresql.org/docs/17/runtime-config-client.html#GUC-IDLE-IN-TRANSACTION-SESSION-TIMEOUT)
- [Logical Replication](https://www.postgresql.org/docs/17/logical-replication.html)

Doctrine: [Migration Classes → isTransactional](https://www.doctrine-project.org/projects/doctrine-migrations/en/stable/reference/migration-classes.html#istransactional).

## Що далі

На кроці 3.2 `CREATE INDEX`, ще не почавши будувати, зупинив усі записи. У лабі 2 те саме зробить
`ALTER TABLE … ADD COLUMN`, який сам виконується за мілісекунди, і в черзі за ним стоятимуть уже не
лише записи, а й читання.
