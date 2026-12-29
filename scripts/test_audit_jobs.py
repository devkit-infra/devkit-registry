#!/usr/bin/env python3
"""Compiles and tests the audit jobs of both service templates with ../devkit-common.

Set MYSQL_TEST_DSN_ROOT to run the reconciliation snapshot against MySQL.
"""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent

TEST = r'''package app

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"errors"
	"fmt"
	"io"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	mysqlDriver "github.com/go-sql-driver/mysql"
	"github.com/devkit-infra/devkit-common/kitexx"
	"gorm.io/driver/mysql"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
)

type fakeDB struct {
	mu       sync.Mutex
	probes   int
	readable bool
	broken   bool
}

type fakeConnector struct{ db *fakeDB }
type fakeDriver struct{}
type fakeConn struct{ db *fakeDB }
type fakeRows struct {
	values []driver.Value
	done   bool
}

func (c fakeConnector) Connect(context.Context) (driver.Conn, error) {
	c.db.mu.Lock()
	defer c.db.mu.Unlock()
	if c.db.broken {
		return nil, errors.New("connection unavailable")
	}
	return &fakeConn{db: c.db}, nil
}
func (fakeConnector) Driver() driver.Driver { return fakeDriver{} }
func (fakeDriver) Open(string) (driver.Conn, error) { return nil, errors.New("unsupported") }
func (*fakeConn) Prepare(string) (driver.Stmt, error) { return nil, errors.New("unsupported") }
func (*fakeConn) Close() error { return nil }
func (*fakeConn) Begin() (driver.Tx, error) { return nil, errors.New("unsupported") }
func (c *fakeConn) QueryContext(_ context.Context, q string, _ []driver.NamedValue) (driver.Rows, error) {
	if q == "SELECT DATABASE()" {
		return &fakeRows{values: []driver.Value{"shop"}}, nil
	}
	c.db.mu.Lock()
	defer c.db.mu.Unlock()
	c.db.probes++
	if c.db.readable {
		return &fakeRows{values: []driver.Value{int64(1)}}, nil
	}
	return nil, &mysqlDriver.MySQLError{Number: 1142, Message: "denied"}
}
func (*fakeRows) Columns() []string { return []string{"value"} }
func (*fakeRows) Close() error { return nil }
func (r *fakeRows) Next(dest []driver.Value) error {
	if r.done {
		return io.EOF
	}
	copy(dest, r.values)
	r.done = true
	return nil
}

func wrap(t *testing.T, db *sql.DB) *gorm.DB {
	t.Helper()
	g, err := gorm.Open(mysql.New(mysql.Config{Conn: db, SkipInitializeWithVersion: true}),
		&gorm.Config{Logger: logger.Discard, DisableAutomaticPing: true})
	if err != nil {
		t.Fatal(err)
	}
	return g
}

func fake(t *testing.T, f *fakeDB) *gorm.DB {
	t.Helper()
	db := sql.OpenDB(fakeConnector{db: f})
	t.Cleanup(func() { db.Close() })
	return wrap(t, db)
}

func runAudit(t *testing.T, rt *kitexx.Runtime) error {
	t.Helper()
	jobs := auditJobs(rt)
	if len(jobs) != 1 || jobs[0].Name != "permission-audit" {
		t.Fatalf("unexpected jobs: %+v", jobs)
	}
	return jobs[0].Run(context.Background())
}

func TestPermissionAuditReplica(t *testing.T) {
	if err := runAudit(t, &kitexx.Runtime{}); err == nil {
		t.Fatal("disabled MySQL must fail")
	}

	primary := &fakeDB{}
	p := fake(t, primary)
	if err := runAudit(t, &kitexx.Runtime{DB: p, ReadDB: p}); err != nil {
		t.Fatal(err)
	}
	if primary.probes != 1 {
		t.Fatalf("shared handle audited %d times", primary.probes)
	}

	shared, err := p.DB()
	if err != nil {
		t.Fatal(err)
	}
	if err := runAudit(t, &kitexx.Runtime{DB: p, ReadDB: wrap(t, shared)}); err != nil {
		t.Fatal(err)
	}
	if primary.probes != 2 {
		t.Fatalf("shared pool audited %d times in total", primary.probes)
	}

	replica := &fakeDB{}
	rt := &kitexx.Runtime{DB: p, ReadDB: fake(t, replica)}
	if err := runAudit(t, rt); err != nil {
		t.Fatal(err)
	}
	if primary.probes != 3 || replica.probes != 1 {
		t.Fatalf("probes: primary %d, replica %d", primary.probes, replica.probes)
	}

	replica.readable = true
	err = runAudit(t, rt)
	if err == nil || !strings.Contains(err.Error(), "read replica") {
		t.Fatalf("readable replica must fail: %v", err)
	}

	primary.readable = true
	replica.broken = true
	replicaDB, err := rt.ReadDB.DB()
	if err != nil {
		t.Fatal(err)
	}
	replicaDB.Close()
	err = runAudit(t, rt)
	if err == nil || !strings.Contains(err.Error(), "is readable") ||
		!strings.Contains(err.Error(), "read replica") ||
		!strings.Contains(err.Error(), "database is closed") {
		t.Fatalf("both failures must be returned: %v", err)
	}
}

func TestAccountSnapshotMySQL(t *testing.T) {
	root := os.Getenv("MYSQL_TEST_DSN_ROOT")
	if root == "" {
		if os.Getenv("TESTX_REQUIRE_MYSQL") == "1" {
			t.Fatal("MYSQL_TEST_DSN_ROOT not set")
		}
		t.Skip("MYSQL_TEST_DSN_ROOT not set")
	}
	admin, err := sql.Open("mysql", root)
	if err != nil {
		t.Fatal(err)
	}
	defer admin.Close()
	name := fmt.Sprintf("audit_snapshot_%d", time.Now().UnixNano())
	if _, err := admin.Exec("CREATE DATABASE `" + name + "`"); err != nil {
		t.Fatal(err)
	}
	defer admin.Exec("DROP DATABASE `" + name + "`")
	cfg, err := mysqlDriver.ParseDSN(root)
	if err != nil {
		t.Fatal(err)
	}
	cfg.DBName = name
	db, err := sql.Open("mysql", cfg.FormatDSN())
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	for _, q := range []string{
		"CREATE TABLE accounts (id VARCHAR(32) PRIMARY KEY, currency VARCHAR(8), balance BIGINT, opening_balance BIGINT) ENGINE=InnoDB",
		"CREATE TABLE ledger (account_id VARCHAR(32), currency VARCHAR(8), amount BIGINT) ENGINE=InnoDB",
		"INSERT INTO accounts VALUES ('a', 'USD', 130, 100), ('b', 'USD', 5, 5)",
		"INSERT INTO ledger VALUES ('a', 'USD', 50), ('a', 'USD', -20)",
	} {
		if _, err := db.Exec(q); err != nil {
			t.Fatal(err)
		}
	}
	got, err := readAccountSnapshot(context.Background(), &kitexx.Runtime{ReadDB: wrap(t, db)})
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != 2 || got[0].AccountID != "a" || got[0].Balance != 130 || got[0].LedgerAmount != 130 ||
		got[1].AccountID != "b" || got[1].LedgerAmount != 5 {
		t.Fatalf("snapshot: %+v", got)
	}
	if _, err := readAccountSnapshot(context.Background(), nil); err == nil {
		t.Fatal("missing database must fail")
	}
	if _, err := db.Exec("DROP TABLE ledger"); err != nil {
		t.Fatal(err)
	}
	if _, err := readAccountSnapshot(context.Background(), &kitexx.Runtime{ReadDB: wrap(t, db)}); err == nil {
		t.Fatal("query failure must fail")
	}
}
'''


def main():
    common = Path(os.environ.get("DEVKIT_COMMON_DIR", ROOT.parent / "devkit-common")).resolve()
    if not (common / "go.mod").is_file():
        raise SystemExit(f"devkit-common checkout not found: {common}")
    paths = [ROOT / "components" / c / "files/app/audit_jobs.go.tmpl"
             for c in ("kitex-service", "hertz-service")]
    if paths[0].read_bytes() != paths[1].read_bytes():
        raise SystemExit("the two templates' app/audit_jobs.go files differ")

    with tempfile.TemporaryDirectory(prefix="audit-jobs-test-") as tmp:
        tmp = Path(tmp)
        module = re.search(r"^module\s+(\S+)", (common / "go.mod").read_text(), re.M).group(1)
        gomod = (common / "go.mod").read_text()
        gomod = re.sub(r"^module\s+\S+", "module example.com/audit-test", gomod, count=1, flags=re.M)
        gomod += f"\nrequire {module} v0.0.0\nreplace {module} => {common}\n"
        (tmp / "go.mod").write_text(gomod)
        shutil.copy(common / "go.sum", tmp / "go.sum")
        for path in paths:
            source = path.read_text().replace("{{.CommonModule}}", module)
            source = source.replace("permissionAuditEnabled = false", "permissionAuditEnabled = true")
            (tmp / "audit_jobs.go").write_text(source)
            (tmp / "audit_jobs_test.go").write_text(TEST.replace("github.com/devkit-infra/devkit-common", module))
            env = dict(os.environ, GOWORK="off")
            formatted = subprocess.run(["gofmt", "-w", "audit_jobs.go", "audit_jobs_test.go"], cwd=tmp, env=env)
            if formatted.returncode:
                raise SystemExit(formatted.returncode)
            print(f"testing {path.relative_to(ROOT)}", flush=True)
            r = subprocess.run(["go", "test", "-mod=mod", "-race", "-count=1", "-v", "."], cwd=tmp, env=env)
            if r.returncode:
                raise SystemExit(r.returncode)


if __name__ == "__main__":
    main()
