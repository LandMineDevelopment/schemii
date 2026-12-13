import assert from "node:assert/strict";
import test from "node:test";

import {
  createStatementIndex,
  sqlForRun,
  sqlStatementRanges,
  transactionTerminalAction,
} from "../../src/schemii/schemii/web/assets/sql-statements.js";

test("statement ranges ignore semicolons inside PostgreSQL strings, identifiers, and comments", () => {
  const sql = `SELECT ';' AS value, "semi;column";
-- not; a statement boundary
SELECT E'escaped\\';value';
/* outer; /* inner; */ still outer; */ SELECT 3;`;

  assert.deepEqual(
    sqlStatementRanges(sql).map(range => range.sql),
    [
      `SELECT ';' AS value, "semi;column"`,
      `-- not; a statement boundary\nSELECT E'escaped\\';value'`,
      `/* outer; /* inner; */ still outer; */ SELECT 3`,
    ],
  );
});

test("statement ranges retain dollar-quoted routine bodies as one statement", () => {
  const sql = `CREATE FUNCTION demo() RETURNS void AS $body$
BEGIN
  PERFORM 1;
END;
$body$ LANGUAGE plpgsql;
SELECT 2;`;
  assert.equal(sqlStatementRanges(sql).length, 2);
  assert.match(sqlStatementRanges(sql)[0].sql, /PERFORM 1;/);
});

test("Run current never consumes the next statement through a dollar in an identifier", () => {
  for (const alias of ["item$tag$value", "_0$$", "a$$b$tag$", "café$$", "計$名$数", "🗂$tag$"]) {
    const first = `SELECT 11 AS ${alias}`;
    const second = "SELECT 22 AS marker";
    const sql = `${first};\n${second};`;
    assert.equal(sqlForRun(sql, first.indexOf("$")), first);
    assert.equal(sqlForRun(sql, sql.indexOf("22")), second);
    assert.equal(sqlForRun(sql, first.length), first);
    assert.equal(sqlForRun(sql, 0, first.length + 1), `${first};`);
    assert.equal(sqlForRun(sql, 0, first.length, { all: true }), sql);
  }
});

test("Run current keeps genuine tagged, untagged and escaped content intact", () => {
  for (const first of [
    "SELECT ($$one; 'two'$$) AS value$$",
    "SELECT $報告_2$one; $別$; two$報告_2$",
    "SELECT $Tag$one; $tag$; two$Tag$",
    "SELECT E'one\\'; two' AS value$e",
    "SELECT E'one' -- continuation\r\n  'two\\'; three'",
    "SELECT 'one\\' AS 例$e, 'two; three'",
    "SELECT 1 AS a$tag$ /* ; $tag$ */ -- ; $$\r, 2",
  ]) {
    const sql = `${first}; SELECT 42;`;
    assert.equal(sqlForRun(sql, first.indexOf(";") + 1), first);
    assert.equal(sqlForRun(sql, sql.indexOf("42")), "SELECT 42");
  }
});

test("selection wins, cursor targets one statement, and run all is explicit", () => {
  const sql = "SELECT 1;\n\nSELECT 2;\nSELECT 3;";
  assert.equal(sqlForRun(sql, 2, 8), "LECT 1");
  assert.equal(sqlForRun(sql, sql.indexOf("2"), sql.indexOf("2")), "SELECT 2");
  assert.equal(sqlForRun(sql, sql.indexOf("\n\n") + 1, sql.indexOf("\n\n") + 1), "SELECT 1");
  assert.equal(sqlForRun(sql, 0, 0, { all: true }), sql);
});

test("terminal commit or rollback is separated from preceding transaction work", () => {
  assert.deepEqual(transactionTerminalAction("UPDATE jobs SET ready = true; COMMIT;"), {
    sql: "UPDATE jobs SET ready = true",
    action: "commit",
  });
  assert.deepEqual(transactionTerminalAction("ROLLBACK TRANSACTION;"), {
    sql: "",
    action: "rollback",
  });
  assert.deepEqual(transactionTerminalAction("ROLLBACK TO SAVEPOINT checkpoint;"), {
    sql: "ROLLBACK TO SAVEPOINT checkpoint;",
    action: null,
  });
});

test("indexed edits resume only at an unchanged parsed boundary and track native offsets", () => {
  const index = createStatementIndex();
  const first = "SELECT $tag$🗂;value$tag$;";
  const prefix = index(first + " SELECT 1", first.length + 9)[0];
  assert.equal(index(first + " SELECT 12", first.length + 10)[0], prefix);
  for (const source of [first, first + " SELECT 1", first + " SELECT 1; SELECT 2",
    first + " /* a; /* nested */ b */ SELECT 3", "SELECT 'a; b; c", "SELECT 'a; b'; SELECT 4", " ; "]) {
    assert.deepEqual(index(source, source.length), sqlStatementRanges(source).map(({ start, end }) => ({ start, end })));
    for (let i = 0; i <= source.length; i++) {
      assert.equal(sqlForRun(source, i, i, { index }), sqlForRun(source, i));
    }
  }
});
