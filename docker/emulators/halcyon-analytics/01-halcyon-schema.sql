-- Halcyon Advisory Group synthetic analytics database for Direct PostgreSQL testing.
-- Mirrors the synthetic world of https://github.com/k-sandhu/emulators.

REVOKE ALL ON DATABASE halcyon_analytics FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

CREATE ROLE halcyon_ro
  LOGIN
  NOSUPERUSER
  NOBYPASSRLS
  NOCREATEROLE
  NOCREATEDB
  NOREPLICATION
  PASSWORD 'halcyon_ro_local_dev';

ALTER ROLE halcyon_ro SET default_transaction_read_only = on;
GRANT CONNECT ON DATABASE halcyon_analytics TO halcyon_ro;

CREATE SCHEMA analytics;

CREATE TABLE analytics.clients_raw (
  client_id text NOT NULL,
  principal_id text NOT NULL,
  tenant_id text NOT NULL,
  client_name text NOT NULL,
  industry text NOT NULL,
  tier text NOT NULL,
  status text NOT NULL,
  partner_email text NOT NULL,
  annual_retainer_usd numeric(14,2) NOT NULL,
  client_since date NOT NULL,
  PRIMARY KEY (client_id, principal_id)
);

CREATE TABLE analytics.engagements_raw (
  engagement_id text NOT NULL,
  principal_id text NOT NULL,
  tenant_id text NOT NULL,
  client_name text NOT NULL,
  service_line text NOT NULL,
  lead_email text NOT NULL,
  status text NOT NULL,
  budget_hours integer NOT NULL,
  billed_hours integer NOT NULL,
  fee_usd numeric(14,2) NOT NULL,
  start_date date NOT NULL,
  PRIMARY KEY (engagement_id, principal_id)
);

CREATE TABLE analytics.invoices_raw (
  invoice_id text NOT NULL,
  principal_id text NOT NULL,
  tenant_id text NOT NULL,
  client_name text NOT NULL,
  invoice_number text NOT NULL,
  status text NOT NULL,
  amount_usd numeric(14,2) NOT NULL,
  issued_date date NOT NULL,
  due_date date NOT NULL,
  PRIMARY KEY (invoice_id, principal_id)
);

-- Seed Halcyon Advisory Group clients (scoped to Maya Chen, Eleanor Whitfield, Arjun Mehta, Victoria Hale)
WITH base_clients(cid, cname, industry, tier, status, partner, retainer, since_dt) AS (
  VALUES
    ('c001', 'Northwind Logistics',        'Transportation & Logistics', 'Enterprise', 'active', 'maya.chen@halcyonadvisory.example',        420000.00, DATE '2021-03-15'),
    ('c002', 'Meridian BioLabs',           'Life Sciences',              'Enterprise', 'active', 'maya.chen@halcyonadvisory.example',        385000.00, DATE '2022-06-01'),
    ('c003', 'Crestview Hospitality',      'Hospitality',                'Mid-Market', 'active', 'eleanor.whitfield@halcyonadvisory.example', 240000.00, DATE '2020-09-10'),
    ('c004', 'Vanguard Precision Mfg',     'Industrial Manufacturing',   'Enterprise', 'active', 'maya.chen@halcyonadvisory.example',        310000.00, DATE '2023-01-20'),
    ('c005', 'Solstice Renewable Energy',  'Clean Energy',               'Enterprise', 'active', 'eleanor.whitfield@halcyonadvisory.example', 495000.00, DATE '2022-11-05'),
    ('c006', 'Redstone Capital Partners',  'Financial Services',         'Enterprise', 'active', 'eleanor.whitfield@halcyonadvisory.example', 550000.00, DATE '2019-07-01'),
    ('c007', 'Pacific Horizon Health',     'Healthcare',                 'Mid-Market', 'active', 'maya.chen@halcyonadvisory.example',        275000.00, DATE '2024-02-12'),
    ('c024', 'Foxglove Fashion House',     'Retail & Apparel',           'Mid-Market', 'active', 'maya.chen@halcyonadvisory.example',        195000.00, DATE '2023-08-18')
),
principals(p) AS (
  VALUES
    ('maya.chen@halcyonadvisory.example'),
    ('eleanor.whitfield@halcyonadvisory.example'),
    ('arjun.mehta@halcyonadvisory.example'),
    ('victoria.hale@halcyonadvisory.example')
)
INSERT INTO analytics.clients_raw
SELECT
  b.cid, p.p, '81580888-ed5e-41a8-9032-a452fe45e1bb',
  b.cname, b.industry, b.tier, b.status, b.partner, b.retainer, b.since_dt
FROM base_clients b
CROSS JOIN principals p;

-- Ryan Murphy (non-leadership) sees only his assigned engagements/clients (Northwind & Foxglove)
INSERT INTO analytics.clients_raw
VALUES
  ('c001', 'ryan.murphy@halcyonadvisory.example', '81580888-ed5e-41a8-9032-a452fe45e1bb', 'Northwind Logistics', 'Transportation & Logistics', 'Enterprise', 'active', 'maya.chen@halcyonadvisory.example', 420000.00, DATE '2021-03-15'),
  ('c024', 'ryan.murphy@halcyonadvisory.example', '81580888-ed5e-41a8-9032-a452fe45e1bb', 'Foxglove Fashion House', 'Retail & Apparel', 'Mid-Market', 'active', 'maya.chen@halcyonadvisory.example', 195000.00, DATE '2023-08-18');

WITH base_eng(eid, cname, svc, lead, status, bh, billed, fee, sdt) AS (
  VALUES
    ('eng-001', 'Northwind Logistics',       'SOC 2 Type II Readiness',      'maya.chen@halcyonadvisory.example',        'in_progress', 480, 365, 168000.00, DATE '2026-07-01'),
    ('eng-002', 'Northwind Logistics',       'Q3 Financial Audit',           'victoria.hale@halcyonadvisory.example',    'in_progress', 320, 290, 125000.00, DATE '2026-08-15'),
    ('eng-003', 'Meridian BioLabs',          'Series C Due Diligence',       'maya.chen@halcyonadvisory.example',        'in_progress', 600, 410, 240000.00, DATE '2026-06-10'),
    ('eng-004', 'Crestview Hospitality',     'Cross-Border Tax Structuring', 'eleanor.whitfield@halcyonadvisory.example', 'completed',   260, 255, 112000.00, DATE '2026-04-01'),
    ('eng-005', 'Solstice Renewable Energy', 'ESG Assurance Advisory',       'eleanor.whitfield@halcyonadvisory.example', 'in_progress', 540, 220, 215000.00, DATE '2026-09-01'),
    ('eng-006', 'Vanguard Precision Mfg',    'ERP Controls Assessment',      'arjun.mehta@halcyonadvisory.example',      'in_progress', 400, 310, 152000.00, DATE '2026-07-15'),
    ('eng-007', 'Foxglove Fashion House',    'UK Subsidiary Payroll Review', 'victoria.hale@halcyonadvisory.example',    'completed',   180, 174,  74000.00, DATE '2026-05-20')
),
principals(p) AS (
  VALUES
    ('maya.chen@halcyonadvisory.example'),
    ('eleanor.whitfield@halcyonadvisory.example'),
    ('arjun.mehta@halcyonadvisory.example'),
    ('victoria.hale@halcyonadvisory.example')
)
INSERT INTO analytics.engagements_raw
SELECT
  b.eid, p.p, '81580888-ed5e-41a8-9032-a452fe45e1bb',
  b.cname, b.svc, b.lead, b.status, b.bh, b.billed, b.fee, b.sdt
FROM base_eng b
CROSS JOIN principals p;

INSERT INTO analytics.engagements_raw
VALUES
  ('eng-001', 'ryan.murphy@halcyonadvisory.example', '81580888-ed5e-41a8-9032-a452fe45e1bb', 'Northwind Logistics', 'SOC 2 Type II Readiness', 'maya.chen@halcyonadvisory.example', 'in_progress', 480, 365, 168000.00, DATE '2026-07-01'),
  ('eng-007', 'ryan.murphy@halcyonadvisory.example', '81580888-ed5e-41a8-9032-a452fe45e1bb', 'Foxglove Fashion House', 'UK Subsidiary Payroll Review', 'victoria.hale@halcyonadvisory.example', 'completed', 180, 174, 74000.00, DATE '2026-05-20');

WITH base_inv(iid, cname, num, status, amt, idt, ddt) AS (
  VALUES
    ('inv-1001', 'Northwind Logistics',       'HAL-2026-1001', 'paid',    84000.00, DATE '2026-09-01', DATE '2026-10-01'),
    ('inv-1002', 'Northwind Logistics',       'HAL-2026-1018', 'open',    62500.00, DATE '2026-10-01', DATE '2026-10-31'),
    ('inv-1003', 'Meridian BioLabs',          'HAL-2026-1004', 'paid',   120000.00, DATE '2026-08-15', DATE '2026-09-14'),
    ('inv-1004', 'Crestview Hospitality',     'HAL-2026-1009', 'overdue', 56000.00, DATE '2026-09-05', DATE '2026-10-05'),
    ('inv-1005', 'Solstice Renewable Energy', 'HAL-2026-1021', 'open',   107500.00, DATE '2026-10-10', DATE '2026-11-09'),
    ('inv-1006', 'Foxglove Fashion House',    'HAL-2026-1012', 'paid',    74000.00, DATE '2026-09-15', DATE '2026-10-15')
),
principals(p) AS (
  VALUES
    ('maya.chen@halcyonadvisory.example'),
    ('eleanor.whitfield@halcyonadvisory.example'),
    ('victoria.hale@halcyonadvisory.example')
)
INSERT INTO analytics.invoices_raw
SELECT
  b.iid, p.p, '81580888-ed5e-41a8-9032-a452fe45e1bb',
  b.cname, b.num, b.status, b.amt, b.idt, b.ddt
FROM base_inv b
CROSS JOIN principals p;

-- Views required by Lumen Copilot Direct PostgreSQL attestation (relkind = 'v')
CREATE VIEW analytics.v_clients AS
SELECT
  tenant_id,
  principal_id,
  client_id,
  client_name,
  industry,
  tier,
  status,
  partner_email,
  annual_retainer_usd,
  client_since
FROM analytics.clients_raw;

CREATE VIEW analytics.v_engagements AS
SELECT
  tenant_id,
  principal_id,
  engagement_id,
  client_name,
  service_line,
  lead_email,
  status,
  budget_hours,
  billed_hours,
  fee_usd,
  start_date
FROM analytics.engagements_raw;

CREATE VIEW analytics.v_invoices AS
SELECT
  tenant_id,
  principal_id,
  invoice_id,
  client_name,
  invoice_number,
  status,
  amount_usd,
  issued_date,
  due_date
FROM analytics.invoices_raw;

GRANT USAGE ON SCHEMA analytics TO halcyon_ro;
GRANT SELECT ON analytics.v_clients, analytics.v_engagements, analytics.v_invoices TO halcyon_ro;
