# Лаба 2. `ALTER TABLE` і черга блокувань

<!-- terminal -->
English: [README.en.md](README.en.md)
<!-- /terminal -->

> Міграція з однієї команди, `ALTER TABLE … ADD COLUMN`, на стенді виконується за 2 мс. На проді
> після неї хвилину не проходив жоден запит до таблиці, навіть читання, а сама команда за цю
> хвилину так і не почала виконуватись. Як таке можливо?

Дані ті самі, що в лабі 1: `orders` на 20 млн рядків, щосекунди ~200 записів і ~200 читань за
id. Маркетинг запускає промокоди, і замовленню потрібна нова колонка:

```sql
ALTER TABLE orders ADD COLUMN promo_code text;
```

Nullable, без default: найбезпечніша зміна схеми, яка буває. Чи так це?

**Перш ніж почати**, запиши, як відповів би на співбесіді: «Треба додати nullable-колонку в
таблицю на 20 млн рядків під навантаженням. Що може піти не так, і як ти напишеш міграцію?» 3–5
речень, не підглядаючи. Наприкінці лаби порівняєш.

**Критерій успіху** (залік наприкінці кроку 3, усе це перевіряє перевірка):
- колонка `promo_code` є на primary і репліці;
- її додано під навантаженням, поки таблицю тримала забута транзакція: міграція хоча б раз
  чекала на lock;
- за весь прогін у `write` і `read` немає помилок блокувань, і жоден запит не чекав 3 с чи довше.

Запусти навантаження. Перед кожним експериментом запиши **прогноз**, потім перевір.

## Крок 1. Наївно

**Прогноз.** Скільки триватиме `ADD COLUMN` на 20 млн рядків? Що помітить навантаження?

```sql
\timing on
ALTER TABLE orders ADD COLUMN promo_code text;
```

1. Скільки тривало? Чому час не залежить від розміру таблиці?
2. Який lock бере `ALTER TABLE`? З чим він конфліктує?
3. **Загадка:** ALTER тривав мілісекунди, і ніхто його не чекав. Але в `read` з'явились
   помилки. Які, скільки і чому саме стільки? Чому їх немає у `write`?

<details><summary>Розбір</summary>

У моєму прогоні 2,2 мс. `ADD COLUMN` без default (і з константним default, починаючи з
PostgreSQL 11) змінює лише каталог: додає рядок у `pg_attribute`. Наявні рядки таблиці не
переписуються. У них просто менше атрибутів, ніж у таблиці, і відсутній читається як NULL.

Lock — `AccessExclusiveLock`, найсильніший: конфліктує з усім, навіть із `AccessShareLock`, який
бере SELECT. Але тримався він мілісекунди, тож ніхто не встиг його помітити.

**Розгадка помилок:** `ERROR: cached plan must not change result type`, рівно 4. `read` — це
`SELECT * FROM orders WHERE id = $1`, і драйвер тримає його на сервері як prepared statement.
Після ALTER у `SELECT *` стало на одну колонку більше, а клієнт уже знає стару форму рядка
результату, тож PostgreSQL відмовляється виконувати збережений statement. Після помилки pgx
(драйвер навантаження) готує statement заново, тому помилок стільки, скільки з'єднань у `read`.
psycopg 3 у моєму тесті цього не робив і падав на кожному виклику (835 помилок за 5 с), доки
з'єднання не перепідключили. `write` нічого не повертає, тож форма результату в нього не
змінилась.

На проді це сплеск помилок у момент міграції, хоча «нічого не блокувалось». Ліки: перелічувати
колонки замість `SELECT *` (Doctrine ORM так і робить) і драйвер, що вміє підготувати statement
заново. `DROP COLUMN` і зміна типу колонки дають те саме.
</details>

Прибери колонку:

```sql
ALTER TABLE orders DROP COLUMN promo_code;
```

**Загадка:** у колонці 20 млн значень, а `DROP COLUMN` теж триває мілісекунди. Куди поділись
дані?

```sql
SELECT attnum, attname, attisdropped FROM pg_attribute
WHERE attrelid = 'orders'::regclass AND attnum > 0;
```

<details><summary>Розбір</summary>

`DROP COLUMN` теж змінює лише каталог (у моєму прогоні 6 мс): колонка лишається в `pg_attribute`
під іменем на зразок `........pg.dropped.8........` з `attisdropped = t`. Дані лежать у рядках,
доки їх не перепишуть: `UPDATE` рядка, `VACUUM FULL`, зміна, що переписує таблицю. А запис у
`pg_attribute` лишається назавжди, і ліміт у 1600 колонок рахує й такі.
</details>

Отже, `AccessExclusiveLock` на кілька мілісекунд нікому не шкодить. А якщо його доведеться чекати?

## Крок 2. Забута транзакція

*Інцидент: деплой з міграцією на одну команду `ADD COLUMN`, і за хвилину лежить увесь сервіс,
навіть сторінки, що лише читають.*

В іншій сесії psql:

```sql
\i labs/02-alter-table-lock-queue/forgotten_tx.sql
```

Ця сесія прочитала одне замовлення в транзакції й замовкла, як psql колеги чи вкладка DBeaver у
режимі ручного commit. Enter поки не тисни.

**Прогноз.** Забута транзакція лише читала, а читання між собою не конфліктують. Що станеться з
ALTER? А з записами й читаннями навантаження?

У першій сесії:

```sql
ALTER TABLE orders ADD COLUMN promo_code text;
```

Почекай 10–15 с.

1. Що з ALTER? Що із записами? А з читаннями?
2. Який lock тримає забута транзакція? Який чекає ALTER, і які чекають сесії навантаження?
3. **Загадка:** забута транзакція тримає lock, сумісний із SELECT. Чому ж читання стоять?
   Подивись, на кого вони чекають: `pg_blocking_pids(pid)` для сесій `loadgen-read`.
4. Скільки це триватиме на проді? Що буде з пулом з'єднань застосунку?

Перерви ALTER (Ctrl+C) і подивись на навантаження. Забуту транзакцію не закривай: вона знадобиться
на кроці 3.

<details><summary>Розбір</summary>

Читання стоять разом із записами: у моєму прогоні за 15 с не пройшов жоден запит, хоча ALTER так
і не почав виконуватись. У `pg_locks` забута транзакція тримає `AccessShareLock`, ALTER чекає
`AccessExclusiveLock`, а всі 4 writers і 4 readers чекають свої `RowExclusiveLock` і
`AccessShareLock`.

**Розгадка: черга блокувань.** `pg_blocking_pids` для читання показує не забуту транзакцію, а
ALTER, тобто сесію, яка ще нічого не тримає. Новий запит перевіряє конфлікт не лише з тими, хто
lock уже має, а й з тими, хто чекає в черзі перед ним. Його `AccessShareLock` несумісний з
`AccessExclusiveLock`, на який чекає ALTER, тож PostgreSQL ставить його в чергу за ALTER. Інакше
потік читань, що перекриваються, ніколи не пустив би ALTER до таблиці.

Тож сервіс лежить, доки жива найдовша транзакція, що встигла торкнутися таблиці. На проді за
секунди закінчуються з'єднання в пулі, запити падають по таймауту, health check-и не проходять.
Скасування ALTER знімає чергу миттєво: у моєму прогоні навантаження ожило в ту ж секунду.

Таблицю довго тримає не лише забута транзакція: звіт чи аналітичний запит, `pg_dump`
(`AccessShareLock` на кожну таблицю, яку дампить, до кінця дампу), довгий батч, відкритий курсор.
Autovacuum поступається DDL сам, крім vacuum-у проти wraparound.
</details>

## Крок 3. Відступити й повторити

З лаби 1 (крок 3.2) ти знаєш `lock_timeout`. Забута транзакція ще відкрита.

**Прогноз.** Скільки тепер стоятиме навантаження, і чим закінчиться міграція?

```sql
SET lock_timeout = '2s';
ALTER TABLE orders ADD COLUMN promo_code text;
```

1. Що сталося з ALTER? Скільки стояли записи й читання?
2. Чим гірший `statement_timeout`? Спробуй `RESET lock_timeout; SET statement_timeout = '2s';` і
   той самий ALTER, потім `RESET statement_timeout`.

<details><summary>Розбір</summary>

`ERROR: canceling statement due to lock timeout` через 2,0 с, навантаження стояло ті самі 2 с
(`p99 2.0s` у ту секунду). Міграція впала, зате сервіс живий.

`statement_timeout = '2s'` тут спрацював так само (`canceling statement due to statement timeout`
через 2,0 с), але обмежує весь час команди, а не очікування lock. Команду, що отримала lock і
довго працює (`CREATE INDEX`, перезапис таблиці в лабі 3), він обірве посередині, коли вона вже
потримала всіх. `lock_timeout` діє на кожне очікування lock окремо, і з помилки одразу видно, що
чекали саме lock.
</details>

### 3.1. Повтор

Одна спроба з `lock_timeout` означає міграцію, що впала, і деплой, що впав. Потрібен повтор:
спроба, пауза, ще спроба, доки таблиця не звільниться або не скінчаться спроби.

Напиши повтор, який додасть колонку, щойно забута транзакція завершиться, і за який жоден запит
застосунку не чекатиме довше `lock_timeout`. Підказки:
[Trapping Errors](https://www.postgresql.org/docs/17/plpgsql-control-structures.html#PLPGSQL-ERROR-TRAPPING),
помилка `lock_not_available`, `pg_sleep`.

**Прогноз.** Поки повтор спить між спробами, чи тримає сесія міграції щось на `orders`?

Запусти повтор, дочекайся двох-трьох невдалих спроб і заверши забуту транзакцію (Enter).

1. Скільки спроб знадобилось? Що бачило навантаження під час кожної?
2. Чи тримає сесія міграції lock між спробами? Перевір у `pg_locks`.
3. Як те саме зробити в Doctrine-міграції?
4. Напиши запит, який перед міграцією покаже, хто тримає `orders`. Чому він не замінює
   `lock_timeout`?

<details><summary>Розбір</summary>

```sql
SET lock_timeout = '2s';
DO $$
BEGIN
  FOR attempt IN 1..30 LOOP
    BEGIN
      ALTER TABLE orders ADD COLUMN promo_code text;
      RAISE NOTICE 'спроба %: готово', attempt;
      RETURN;
    EXCEPTION WHEN lock_not_available THEN
      RAISE NOTICE 'спроба %: таблиця зайнята', attempt;
      PERFORM pg_sleep(3);
    END;
  END LOOP;
  RAISE EXCEPTION 'таблиця була зайнята всі 30 спроб';
END
$$;
```

У моєму прогоні дві спроби відступили після 2 с очікування, третя пройшла одразу після Enter.
За весь прогін `write max` і `read max` 2,0 с, без помилок блокувань.

Між спробами сесія нічого не тримає на `orders`: блок `BEGIN … EXCEPTION` працює як savepoint, і
його відкат знімає lock, взятий усередині. Але після вдалої спроби lock живе до кінця всієї
транзакції DO, тож після ALTER у ній не має бути нічого довгого (пастка 3.3).

Вбудованого повтору в Doctrine немає. Варіанти: `SET lock_timeout` першою командою міграції і
повтор `doctrine:migrations:migrate` у скрипті деплою (невдала спроба відкочує транзакцію
міграції й нічого не лишає), або блок DO, як вище, прямо в `addSql`. Паузу між спробами краще
брати з випадковою добавкою, щоб не стукати в такт із чужими запитами. Так влаштовані й готові
хелпери, наприклад `with_lock_retries` у GitLab: серія спроб зі зростаючим `lock_timeout`.

Хто тримає таблицю, видно до старту:

```sql
SELECT a.pid, a.application_name, a.state, now() - a.xact_start AS in_tx, l.mode
FROM pg_locks AS l
JOIN pg_stat_activity AS a USING (pid)
WHERE l.relation = 'orders'::regclass
  AND l.granted
  AND a.pid <> pg_backend_pid()
  AND a.xact_start < now() - interval '5 seconds';
```

Але між перевіркою й ALTER може стартувати новий звіт, тож перевірка лише підказує, чи варто
починати зараз, а захищає `lock_timeout`.
</details>

### 3.2. Пастка: `lock_timeout` для всіх

*Інцидент: щоб міграції не вішали прод, `lock_timeout = '2s'` поставили всій ролі застосунку.
Тепер іноді падають оплати з помилкою блокування.*

**Прогноз.** `lock_timeout` стосується лише DDL?

У першій сесії:

```sql
BEGIN;
UPDATE orders SET status = 1 WHERE id = 1;
```

У другій:

```sql
SET lock_timeout = '2s';
UPDATE orders SET status = 2 WHERE id = 1;
```

Потім `ROLLBACK;` у першій.

1. Що отримала друга сесія?
2. Де тоді задавати `lock_timeout`?

<details><summary>Розбір</summary>

`ERROR: canceling statement due to lock timeout` з `CONTEXT: while updating tuple (…) in relation
"orders"` через 2,0 с. `lock_timeout` діє на будь-яке очікування lock, зокрема рядка. Два
запити, що змінюють одне замовлення, звичайно чекають один одного мілісекунди. Але під
навантаженням часом чекатимуть довше, і тоді замість затримки буде помилка. А запити застосунку,
що стоять у черзі за ALTER, теж отримають помилку замість очікування.

Задавай `lock_timeout` лише в сесії міграції: `SET` на її початку або окрема роль для міграцій
(`ALTER ROLE migrator SET lock_timeout = '2s'`). За PgBouncer у transaction mode тільки
`SET LOCAL` у транзакції: звичайний `SET` лишиться на серверному з'єднанні й дістанеться іншому
клієнту.
</details>

### 3.3. Пастка: дві команди в одній транзакції

*Інцидент: міграція з `lock_timeout`, таблицю ніхто не тримав, а сервіс 15 секунд не відповідав.*

Прибери колонку й повтори міграцію так, як її написали б у Doctrine: в одній транзакції, разом з
індексом, бо замовлення шукатимуть за промокодом.

```sql
ALTER TABLE orders DROP COLUMN promo_code;

BEGIN;
SET LOCAL lock_timeout = '2s';
ALTER TABLE orders ADD COLUMN promo_code text;
CREATE INDEX orders_promo_code_idx ON orders (promo_code);
COMMIT;
```

**Прогноз.** З лаби 1: `CREATE INDEX` зупиняє записи, але не читання. ALTER триває мілісекунди. А
разом?

1. Що із записами, а що з читаннями? Як довго?
2. Чому не допоміг `lock_timeout`?
3. Як розбити цю міграцію?

<details><summary>Розбір</summary>

Стояли і записи, і читання: у моєму прогоні ALTER зайняв 1 мс, `CREATE INDEX` 14 с, і 16 с не
пройшов жоден запит. А 4 читання, що дочекались, ще й упали з `cached plan must not change result
type` з кроку 1.

Lock тримається до кінця транзакції, а не команди: `AccessExclusiveLock` від ALTER жив усю
побудову індексу. `lock_timeout` обмежує очікування lock, а не те, скільки його тримають, а
чекати тут не довелось.

Правильно: ALTER окремою короткою транзакцією, індекс окремою нетранзакційною міграцією через
`CREATE INDEX CONCURRENTLY` (лаба 1). Правило: після команди, що бере `AccessExclusiveLock`, у
транзакції не має бути нічого довгого.
</details>

Прибери індекс і колонку:

```sql
DROP INDEX CONCURRENTLY orders_promo_code_idx;
ALTER TABLE orders DROP COLUMN promo_code;
```

**Залік.** Перезапусти навантаження: перевірка оцінює останній прогін. Відкрий забуту транзакцію
й додай колонку так, як зробив би на проді, не знаючи, хто тримає таблицю. Коли міграція
відступить хоча б двічі, заверши забуту транзакцію, дочекайся кінця міграції і запусти перевірку.

## Крок 4. Репліка

*Інцидент: міграція на primary пройшла за 3 мс, а репліка пів хвилини не відповідала,
відставала, і аналітик втратив свою сесію.*

На primary таблицю ніхто не тримає. Зате в новій сесії psql підключись до репліки й відкрий
забуту транзакцію там:

```sql
\c - - replica
\i labs/02-alter-table-lock-queue/forgotten_tx.sql
```

**Прогноз.** На primary ALTER пройде миттєво. Чи помітить щось репліка?

На primary додай ще одну колонку:

```sql
ALTER TABLE orders ADD COLUMN utm_source text;
```

Одразу після цього на репліці, в окремій від забутої транзакції сесії:

```sql
SELECT id, status FROM orders WHERE id = 1;
```

Поглядай на відставання репліки.

1. Скільки тривав ALTER на primary? Що з відставанням репліки?
2. Що з `SELECT` на репліці? На кого він чекає (`pg_blocking_pids` і `backend_type` у
   `pg_stat_activity` репліки)?
3. Що сталося через ~30 с? Натисни Enter у забутій транзакції й прочитай повідомлення.
4. Чому `lock_timeout` на primary тут не допоміг би? Що допомогло б?

<details><summary>Розбір</summary>

ALTER на primary зайняв 3 мс. Але `AccessExclusiveLock` пишеться у WAL, і репліка, програючи WAL,
бере той самий lock. Процес відновлення (`backend_type = startup`) чекав `Lock:relation` за
забутою транзакцією, а `SELECT` на репліці став у чергу за ним: черга з кроку 2, тільки на
репліці. До того ж зупинилось програвання всього WAL, а не лише змін `orders`: у моєму прогоні
відставання дійшло до 58 МБ і 29,8 с.

Через 30 с (`max_standby_streaming_delay` за замовчуванням) репліка обірвала забуту транзакцію:
`FATAL: terminating connection due to conflict with recovery`,
`DETAIL: User was holding a relation lock for too long.` За секунду репліка наздогнала primary, а
`SELECT`, що простояв 30 с, пройшов.

`lock_timeout` на primary нічого не бачить, бо на primary конфлікту немає. Регулюється це лише на
репліці: менший `max_standby_streaming_delay` швидше обриває запити, більший дає їм жити, але
репліка довше відстає. Ще `idle_in_transaction_session_timeout` для сесій на репліці або окрема
репліка для аналітики. `hot_standby_feedback` тут не допомагає: він береже рядки, які VACUUM
прибрав би з-під запитів на репліці, а не блокування.
</details>

## Що відповісти на інтерв'ю

Дістань відповідь, яку писав на початку, і напиши нову, не підглядаючи. Порівняй обидві між собою
і з прикладом: що з'явилось, чого раніше не було?

<details><summary>Приклад відповіді</summary>

`ADD COLUMN` без default або з константним default змінює лише каталог і триває мілісекунди, але
бере `AccessExclusiveLock`, що конфліктує навіть із SELECT. Небезпечний не час виконання, а
очікування: якщо таблицю тримає довга транзакція (забута сесія, звіт, `pg_dump`), ALTER чекає, а
за ним у черзі стають усі нові запити до таблиці, і сервіс лежить, доки та транзакція жива.

Тому в міграції `SET lock_timeout = '2s'`, тільки в її сесії, а не для ролі застосунку, і повтор
з паузою: невдала спроба коштує сервісу 2 с, а не хвилини. Перед стартом дивлюся в `pg_locks` і
`pg_stat_activity`, хто тримає таблицю. Одна така команда на транзакцію: lock живе до commit, тож
після ALTER нічого довгого, а індекс окремою міграцією через `CONCURRENTLY`.

Ще дві речі. Сервіси з prepared `SELECT *` після ALTER отримають сплеск `cached plan must not
change result type`, тому колонки краще перелічувати. А на репліці той самий lock програється з
WAL, і довгий запит там зупиняє реплікацію аж до `max_standby_streaming_delay`.

У MySQL та сама черга, але на metadata lock: `Waiting for table metadata lock`, а
`lock_wait_timeout` там за замовчуванням рік.
</details>

## Для допитливих

Відповідей тут немає: стенд у тебе, перевір сам.

- `ALTER TABLE orders ADD COLUMN customer_ref bigint REFERENCES customers (id)`: які lock-и і на
  яких таблицях він бере? Скільки найдовше чекатиме міграція з `lock_timeout = '2s'`? Що змінить
  `NOT VALID`?
- Відкрий дві забуті транзакції: першу до ALTER, другу, коли ALTER уже чекає. Що з другою?
- `LOCK TABLE orders IN ACCESS EXCLUSIVE MODE NOWAIT` проти `lock_timeout`: коли що краще?
- Перед `\i …/forgotten_tx.sql` виконай у тій самій сесії
  `SET idle_in_transaction_session_timeout = '10s'`. Що станеться із забутою транзакцією, і що
  побачить її клієнт?

## Документація

PostgreSQL 17, як на стенді:

- [Table-Level Locks](https://www.postgresql.org/docs/17/explicit-locking.html#LOCKING-TABLES): що з чим конфліктує
- [ALTER TABLE](https://www.postgresql.org/docs/17/sql-altertable.html): який lock бере кожна форма, і коли вона переписує таблицю
- [`lock_timeout`](https://www.postgresql.org/docs/17/runtime-config-client.html#GUC-LOCK-TIMEOUT),
  [`statement_timeout`](https://www.postgresql.org/docs/17/runtime-config-client.html#GUC-STATEMENT-TIMEOUT),
  [`idle_in_transaction_session_timeout`](https://www.postgresql.org/docs/17/runtime-config-client.html#GUC-IDLE-IN-TRANSACTION-SESSION-TIMEOUT)
- [`pg_locks`](https://www.postgresql.org/docs/17/view-pg-locks.html),
  [`pg_blocking_pids`](https://www.postgresql.org/docs/17/functions-info.html),
  [`pg_stat_activity`](https://www.postgresql.org/docs/17/monitoring-stats.html#MONITORING-PG-STAT-ACTIVITY-VIEW)
- [PL/pgSQL: Trapping Errors](https://www.postgresql.org/docs/17/plpgsql-control-structures.html#PLPGSQL-ERROR-TRAPPING),
  [коди помилок](https://www.postgresql.org/docs/17/errcodes-appendix.html)
- [PREPARE](https://www.postgresql.org/docs/17/sql-prepare.html): коли збережений план перебудовується
- [Hot Standby → Handling Query Conflicts](https://www.postgresql.org/docs/17/hot-standby.html#HOT-STANDBY-CONFLICT),
  [`max_standby_streaming_delay`](https://www.postgresql.org/docs/17/runtime-config-replication.html#GUC-MAX-STANDBY-STREAMING-DELAY),
  [`hot_standby_feedback`](https://www.postgresql.org/docs/17/runtime-config-replication.html#GUC-HOT-STANDBY-FEEDBACK)

Doctrine: [Migration Classes](https://www.doctrine-project.org/projects/doctrine-migrations/en/stable/reference/migration-classes.html).

## Що далі

Тут ALTER тримав lock мілісекунди, і вся біда була в очікуванні. У лабі 3
`ALTER COLUMN id TYPE bigint` тримає той самий `AccessExclusiveLock` хвилини, поки переписує 20 млн
рядків, і `lock_timeout` уже не рятує: проблема не в черзі, а в самій команді.
