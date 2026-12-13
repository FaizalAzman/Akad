import Link from 'next/link';
import { CodePanel } from '@/components/home/code-panel';
import { InstallCommand } from '@/components/home/install-command';
import { akadVersion, pypiUrl, repoUrl } from '@/lib/shared';

const CONTRACT = `
apiVersion: datacontract/v1
kind: DataContract
metadata:
  name: daily_sales
  version: "1.0.0"
  owner: { team: Data Engineering, email: data@example.com }
dataset:
  format: parquet
  location: s3://silver/daily_sales/
on_breach: fail
schema:
  columns:
    - { name: sale_id, type: string, nullable: false }
    - { name: amount, type: float, nullable: false }
    - name: currency_code
      type: string
      allowed_values: [MYR, USD, SGD]
quality:
  - { column: amount, min_value: 0.01 }
business_rules:
  - name: positive_amount
    expression: "amount > 0"
    key: [sale_id]
`;

const PIPELINE = `
from akad import DataContractValidator

# Raises DataContractBreachError on a breach: the
# task fails and nothing reaches Gold or the warehouse.
DataContractValidator(
    contract_path="contracts/daily_sales.yaml",
    redact_values=True,
).validate()
`;

const OUTPUT = `
DataContractBreachError: Contract "daily_sales" breached.
3 clause(s) failed: schema.allowed_values(currency_code),
quality.min_value(amount), business_rule(positive_amount).

# exc.result.failed_clauses[2].violating_keys
[{"sale_id": "SALE-2026-12-00499"}]
`;

const TRACE = `
row_rules:
  - name: RI-05-impaired-stage3
    where: "dpd >= 90"
    expect: "ecl_stage == 3"
    key: [facility_id]
    source:
      clause: BNM-R05
      doc: BNM-Credit-Risk
      ref: s.12.4
      status: VERIFIED
`;

const FEATURES = [
  {
    title: 'Contracts in YAML',
    body: 'Define schema, types, nullability, allowed values, freshness, volume trends, and quality bounds in Git alongside the pipeline that produces the data.',
  },
  {
    title: 'Rules across rows, tables, and months',
    body: 'Compile row, aggregate, reconciliation, temporal, and state-transition rules to SQL on in-process DuckDB—reconcile a loan book against the general ledger or block invalid month-over-month transitions.',
  },
  {
    title: 'Traceable to the clause',
    body: 'Link any rule to the regulatory clause it enforces. Validation results include the citation, and akad trace exports an audit-ready traceability matrix.',
  },
  {
    title: 'Fail closed',
    body: 'Halt the pipeline on a contract breach or unreadable dataset instead of failing silently. Errors report the failed clauses, and keyed rules pinpoint the violating rows.',
  },
  {
    title: 'Breaking changes caught in CI',
    body: 'Run akad diff on pull requests to compare contract versions and flag any change that weakens a downstream guarantee before merge.',
  },
  {
    title: 'No server to run',
    body: 'Ship a lightweight Python library and CLI with zero infrastructure. Validate Parquet on disk or S3, any SQLAlchemy database, Apache Iceberg, or an in-memory DataFrame.',
  },
];

const RUNS_ON = ['Airflow', 'AWS Glue', 'Dagster', 'GitHub Actions', 'cron', 'Jupyter'];

export default function HomePage() {
  return (
    <main className="flex flex-1 flex-col">
      {/* Hero */}
      <section className="relative overflow-hidden border-b">
        <div className="hero-grid pointer-events-none absolute inset-0 opacity-60" />
        <div className="relative mx-auto flex max-w-5xl flex-col items-center px-6 pb-20 pt-24 text-center md:pt-32">
          <Link
            href="/docs/changelog"
            className="mb-8 inline-flex items-center gap-2 rounded-full border bg-fd-background/80 px-3 py-1 text-xs font-medium text-fd-muted-foreground backdrop-blur transition-colors hover:text-fd-foreground"
          >
            <span className="size-1.5 rounded-full bg-fd-primary" />
            akad-framework {akadVersion} is out
            <span aria-hidden="true">→</span>
          </Link>
          <h1 className="max-w-4xl text-balance text-4xl font-semibold tracking-tight md:text-6xl">
            Stop bad data at the gate,{' '}
            <span className="text-fd-primary">and know exactly why.</span>
          </h1>
          <p className="mt-6 max-w-2xl text-balance text-lg text-fd-muted-foreground">
            Akad is a lightweight Python library and CLI for enforcing data contracts and regulatory rules
            on batch datasets. Declare what your data must guarantee—Akad checks it inside your pipeline and
            pinpoints the exact clauses and rows that failed.
          </p>
          <div className="mt-10 flex flex-col items-center gap-4 sm:flex-row">
            <Link
              href="/docs/quickstart"
              className="rounded-lg bg-fd-primary px-5 py-2.5 text-sm font-medium text-fd-primary-foreground shadow-sm transition-opacity hover:opacity-90"
            >
              Get started
            </Link>
            <Link
              href="/docs"
              className="rounded-lg border bg-fd-background px-5 py-2.5 text-sm font-medium transition-colors hover:bg-fd-accent"
            >
              Read the docs
            </Link>
          </div>
          <div className="mt-8">
            <InstallCommand command="pip install akad-framework" />
          </div>
        </div>
      </section>

      {/* Contract -> gate -> answer */}
      <section className="border-b">
        <div className="mx-auto max-w-6xl px-6 py-20">
          <div className="mb-10 max-w-2xl">
            <p className="text-sm font-medium text-fd-primary">How it works</p>
            <h2 className="mt-2 text-3xl font-semibold tracking-tight">One file, one call, one clear answer.</h2>
            <p className="mt-3 text-fd-muted-foreground">
              Define the contract in YAML and validate before publishing. If the data breaks a rule, the run
              halts immediately and reports the exact clauses and keys that failed.
            </p>
          </div>
          <div className="grid gap-4 lg:grid-cols-2 lg:items-start">
            <CodePanel code={CONTRACT} lang="yaml" title="contracts/daily_sales.yaml" />
            <div className="flex flex-col gap-4">
              <CodePanel code={PIPELINE} lang="python" title="pipeline.py" />
              <CodePanel code={OUTPUT} lang="python" title="Task log" />
            </div>
          </div>
        </div>
      </section>

      {/* Features */}
      <section className="border-b">
        <div className="mx-auto max-w-6xl px-6 py-20">
          <div className="mb-10 max-w-2xl">
            <p className="text-sm font-medium text-fd-primary">What it checks</p>
            <h2 className="mt-2 text-3xl font-semibold tracking-tight">From column types to regulatory invariants.</h2>
          </div>
          <div className="grid gap-px overflow-hidden rounded-xl border bg-fd-border sm:grid-cols-2 lg:grid-cols-3">
            {FEATURES.map((f) => (
              <div key={f.title} className="bg-fd-background p-6">
                <h3 className="font-semibold">{f.title}</h3>
                <p className="mt-2 text-sm leading-relaxed text-fd-muted-foreground">{f.body}</p>
              </div>
            ))}
          </div>
        </div>
      </section>

      {/* Regulatory traceability */}
      <section className="border-b bg-fd-card/40">
        <div className="mx-auto grid max-w-6xl items-center gap-10 px-6 py-20 lg:grid-cols-2">
          <div>
            <p className="text-sm font-medium text-fd-primary">Built for regulated data</p>
            <h2 className="mt-2 text-3xl font-semibold tracking-tight">Every rule points back to its source.</h2>
            <p className="mt-4 text-fd-muted-foreground">
              <em>Akad</em> is Malay and Arabic for <em>contract</em>—the foundation of every Islamic
              finance product. Built for central-bank reporting, Akad lets each rule cite its source
              regulation, clause, and verification status. Breaches carry that citation automatically, and{' '}
              <code className="text-sm">akad trace</code> exports an audit-ready traceability matrix.
            </p>
            <Link href="/docs/examples" className="mt-6 inline-block text-sm font-medium text-fd-primary hover:underline">
              See the worked banking example →
            </Link>
          </div>
          <CodePanel code={TRACE} lang="yaml" title="contracts/financing_book.yaml" />
        </div>
      </section>

      {/* Runs on */}
      <section className="border-b">
        <div className="mx-auto flex max-w-6xl flex-col items-center gap-6 px-6 py-14 text-center">
          <p className="text-sm text-fd-muted-foreground">Runs anywhere Python runs</p>
          <ul className="flex flex-wrap justify-center gap-3">
            {RUNS_ON.map((name) => (
              <li key={name} className="rounded-full border px-4 py-1.5 text-sm font-medium">
                {name}
              </li>
            ))}
          </ul>
        </div>
      </section>

      {/* CTA */}
      <section>
        <div className="mx-auto flex max-w-3xl flex-col items-center px-6 py-24 text-center">
          <h2 className="text-balance text-3xl font-semibold tracking-tight md:text-4xl">
            Gate your first dataset in minutes.
          </h2>
          <p className="mt-4 text-fd-muted-foreground">
            Scaffold a contract from existing data, tighten the rules, and enforce them in your pipeline.
          </p>
          <div className="mt-8 flex flex-col items-center gap-4 sm:flex-row">
            <Link
              href="/docs/quickstart"
              className="rounded-lg bg-fd-primary px-5 py-2.5 text-sm font-medium text-fd-primary-foreground shadow-sm transition-opacity hover:opacity-90"
            >
              Quick Start
            </Link>
            <a href={repoUrl} className="rounded-lg border px-5 py-2.5 text-sm font-medium transition-colors hover:bg-fd-accent">
              GitHub
            </a>
            <a href={pypiUrl} className="rounded-lg border px-5 py-2.5 text-sm font-medium transition-colors hover:bg-fd-accent">
              PyPI
            </a>
          </div>
        </div>
      </section>

      <footer className="border-t">
        <div className="mx-auto flex max-w-6xl flex-col items-center justify-between gap-2 px-6 py-8 text-sm text-fd-muted-foreground sm:flex-row">
          <p>MIT © Faizal Azman</p>
          <p className="font-mono text-xs">akad-framework v{akadVersion}</p>
        </div>
      </footer>
    </main>
  );
}
