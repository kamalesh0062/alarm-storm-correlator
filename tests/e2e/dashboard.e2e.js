// End-to-end walkthrough of the dashboard in a real browser (Playwright).
// Start the app first:  USE_LLM=false streamlit run ui/app.py --server.port 8501   (with an EMPTY users.json)
// Then:                 node tests/e2e/dashboard.e2e.js <screenshot-dir>
const { chromium } = require('playwright');
const { execSync } = require('child_process');
const path = require('path');
const ROOT = path.resolve(__dirname, '..', '..');
const auditHas = (action, extra = '') => {
  const out = execSync(`python -c "import json,config; ev=[json.loads(l) for l in open(config.AUDIT_FILE)]; print(sum(1 for e in ev if e['action']=='${action}' ${extra}))"`, { cwd: ROOT }).toString().trim();
  return parseInt(out, 10);
};
const OUT = process.argv[2] || '.';
const BASE = process.env.BASE_URL || 'http://localhost:8501';
const results = []; const errors = [];
const ok = (name, cond, extra = '') => { results.push(`${cond ? 'PASS' : 'FAIL'}  ${name}${extra ? '  (' + extra + ')' : ''}`); if (!cond) errors.push(name); };

async function settle(p, extra = 800) {
  await p.waitForTimeout(1200);
  for (let i = 0; i < 160; i++) { if (!(await p.locator('[data-testid="stStatusWidget"]').count())) break; await p.waitForTimeout(500); }
  await p.waitForTimeout(extra);
}
async function exceptions(p, where) {
  const ex = await p.locator('[data-testid="stException"]').allInnerTexts();
  if (ex.length) { errors.push(`${where}: ${ex.join(' ').slice(0, 300)}`); results.push(`FAIL  no exception on ${where}`); }
}
async function go(p, path) { await p.goto(`${BASE}/${path}`, { waitUntil: 'domcontentloaded', timeout: 90000 }); await settle(p); }
async function login(p, user, pw) {
  await go(p, '');
  await p.getByLabel('Username').fill(user); await p.getByLabel('Password', { exact: true }).fill(pw);
  await p.getByRole('button', { name: 'Sign in' }).click(); await settle(p);
}
async function signOut(p) { await p.getByRole('button', { name: /Sign out/ }).first().click(); await settle(p); }
async function changePw(p, temp, pw) {
  await p.getByLabel('Temporary password').fill(temp); await p.getByLabel('New password', { exact: true }).fill(pw);
  await p.getByLabel('Repeat new password').fill(pw); await p.getByRole('button', { name: 'Save and continue' }).click(); await settle(p);
  ok('forced password change accepted', await p.getByText('Choose a new password').count() === 0);
}
async function createUser(p, name, username, roleLabel) {
  await p.getByLabel('Full name').fill(name); await p.getByLabel('Username', { exact: true }).first().fill(username);
  const form = p.locator('[data-testid="stForm"]').filter({ hasText: 'Create with temporary password' });
  await form.locator('[data-testid="stSelectbox"]').click(); await p.getByRole('option', { name: roleLabel }).click();
  await p.getByRole('button', { name: 'Create with temporary password' }).click(); await settle(p);
  return (await p.locator('[data-testid="stAlert"] code').first().innerText()).trim();
}

(async () => {
  const browser = await chromium.launch();
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 1100 } });
  const p = await ctx.newPage();
  p.on('pageerror', e => errors.push('pageerror: ' + e.message));

  // 1. first run: create the administrator
  await go(p, '');
  const seen = async (text, ms = 30000) => { try { await p.getByText(text).first().waitFor({ timeout: ms }); return true; } catch { return false; } };
  ok('first run shows admin setup', await seen('Create the administrator'));
  await p.screenshot({ path: `${OUT}/01_setup.png` });
  await p.getByLabel('Full name').fill('Priya Raman'); await p.getByLabel('Username').fill('priya');
  await p.getByLabel('Password', { exact: true }).fill('Adm1n-pass'); await p.getByLabel('Repeat password').fill('Adm1n-pass');
  await p.getByRole('button', { name: /Create administrator/ }).click(); await settle(p);
  ok('admin signed in after setup', await p.getByText('Priya Raman').count() > 0);
  await p.reload({ waitUntil: 'domcontentloaded' }); await settle(p);
  ok('sign-in survives a browser refresh', await p.getByText('Priya Raman').count() > 0 && await p.getByRole('button', { name: 'Sign in' }).count() === 0);
  const cookies = await ctx.cookies();
  const sc = cookies.find(c => c.name === 'stormlens_session');
  ok('session cookie is SameSite=Strict', !!sc && sc.sameSite === 'Strict');
  await p.getByRole('button', { name: 'Load demo dataset' }).click(); await settle(p, 1500);
  await exceptions(p, 'overview');
  ok('demo data loaded', await seen('Incident log', 90000) && await p.getByText('Network Operations Overview').count() > 0);
  ok('admin sees getting-started checklist', await seen('Set up StormLens'));
  await p.screenshot({ path: `${OUT}/02_overview_admin.png` });
  // system status
  await go(p, 'system'); await exceptions(p, 'system');
  ok('system status shows all MCP servers healthy', await seen('Components healthy') && await p.locator('.health-row').filter({ hasText: 'Healthy' }).count() >= 3);
  await p.screenshot({ path: `${OUT}/02b_system.png` });
  // quick find jumps to an incident
  await go(p, '');
  const qf = p.locator('[data-testid="stSidebar"] [data-testid="stSelectbox"]').first();
  await qf.click(); await p.keyboard.type('SPAN'); await p.waitForTimeout(400); await p.keyboard.press('Enter'); await settle(p);
  ok('quick find opens incident detail', await seen('Everything about one incident') && await p.getByText('SPAN-').count() > 0);

  // 2. admin creates a lead and an operator
  await go(p, 'users'); await exceptions(p, 'users');
  const leoTemp = await createUser(p, 'Leo Lead', 'leo', 'NOC lead');
  ok('lead created with temp password', /^[A-Za-z]{8}\d{3}$/.test(leoTemp));
  const omarTemp = await createUser(p, 'Omar Operator', 'omar', 'Operator');
  ok('operator created with temp password', /^[A-Za-z]{8}\d{3}$/.test(omarTemp));
  await p.screenshot({ path: `${OUT}/03_users.png` });
  await signOut(p);
  ok('sign out returns to login', await p.getByRole('button', { name: 'Sign in' }).count() > 0);
  await p.reload({ waitUntil: 'domcontentloaded' }); await settle(p);
  ok('sign-out survives a refresh (no auto re-login)', await p.getByRole('button', { name: 'Sign in' }).count() > 0);
  await p.screenshot({ path: `${OUT}/04_login.png` });

  // 3. wrong password
  await login(p, 'leo', 'not-the-password1');
  ok('wrong password rejected generically', await p.getByText('Invalid username or password').count() > 0);

  // 4. operator: forced password change, read-only approvals
  await login(p, 'omar', omarTemp);
  ok('operator forced to change temp password', await p.getByText('Choose a new password').count() > 0);
  await changePw(p, omarTemp, 'Blue-river7');
  await go(p, 'approvals'); await exceptions(p, 'approvals (operator)');
  const approveOp = p.getByRole('button', { name: /Approve$/ }).first();
  ok('operator sees read-only notice', await p.getByText('only NOC leads and administrators can approve').count() > 0);
  ok('operator Approve button disabled', await approveOp.isDisabled());
  ok('operator has no Users page', await p.getByRole('link', { name: /Users & roles/ }).count() === 0);
  ok('operator has no Audit page', await p.getByRole('link', { name: /Audit log/ }).count() === 0);
  ok('operator has no System status page', await p.getByRole('link', { name: /System status/ }).count() === 0);
  await p.screenshot({ path: `${OUT}/05_operator_readonly.png` });
  await signOut(p);

  // 5. lead approves, opens incident detail
  await login(p, 'leo', leoTemp); await changePw(p, leoTemp, 'Green-hill8');
  await go(p, 'approvals');
  ok('pending cards show the SLA timer', await p.getByText(/waiting|overdue/).count() > 0);
  // reject needs a reason
  const before0 = await p.locator('[class*="st-key-card-"]').count();
  await p.getByRole('button', { name: /Reject$/ }).first().click(); await settle(p);
  const dlg = p.getByRole('dialog');
  await dlg.getByRole('button', { name: /Reject incident/ }).click(); await settle(p);
  ok('reject without a reason is refused', await dlg.getByText('Please give a short reason').count() > 0);
  await dlg.getByRole('textbox').fill('Planned maintenance on this span'); await dlg.getByRole('textbox').press('Tab');
  await dlg.getByRole('button', { name: /Reject incident/ }).click(); await settle(p);
  ok('reject with a reason removes the card', await p.locator('[class*="st-key-card-"]').count() === before0 - 1);
  ok('reject reason is in the audit log', auditHas('reject', "and e['details'].get('reason')=='Planned maintenance on this span'") === 1);
  const before = await p.locator('[class*="st-key-card-"]').count();
  await p.getByRole('button', { name: /Approve$/ }).first().click(); await settle(p);
  await exceptions(p, 'approve');
  const after = await p.locator('[class*="st-key-card-"]').count();
  ok('lead approval removes the card', after === before - 1, `${before} -> ${after}`);
  await p.getByRole('button', { name: /Details$/ }).first().click(); await settle(p);
  await exceptions(p, 'incident detail');
  ok('incident detail page opens', await p.getByText('Incident detail').count() > 0 && await p.getByRole('tab', { name: 'Decision & audit' }).count() > 0);
  await p.screenshot({ path: `${OUT}/06_incident_detail.png` });
  await p.getByRole('button', { name: /Approve$/ }).first().click(); await settle(p);   // decide from the detail page
  await exceptions(p, 'approve from detail');
  await p.getByRole('tab', { name: 'Topology' }).click(); await settle(p);
  await p.getByRole('tab', { name: 'Decision & audit' }).click(); await settle(p);
  ok('decision signed with the lead identity', await p.getByText('Leo Lead (leo)').count() > 0);
  await go(p, 'tickets'); await exceptions(p, 'tickets');
  await signOut(p);

  // 6. admin: audit log, live mode
  await login(p, 'priya', 'Adm1n-pass');
  await go(p, 'audit'); await exceptions(p, 'audit');
  ok('audit page lists events', await p.getByText('Activity by action').count() > 0);
  const [dl] = await Promise.all([p.waitForEvent('download'), p.getByRole('button', { name: /Export CSV/ }).click()]);
  await settle(p);
  ok('audit CSV downloads and the export is audited', (await dl.suggestedFilename()) === 'audit-log.csv' && auditHas('export') >= 1);
  await p.screenshot({ path: `${OUT}/07_audit.png` });
  for (const pg of ['', 'storms', 'topology', 'evaluation', 'architecture', 'incident', 'system', 'users', 'tickets', 'approvals']) { await go(p, pg); await exceptions(p, pg || 'overview'); }
  await p.getByRole('button', { name: /Start live feed/ }).click(); await settle(p);
  ok('live feed starts', await p.getByText('LIVE').count() > 0);
  await p.waitForTimeout(26000); await settle(p);
  await p.screenshot({ path: `${OUT}/08_live.png` });
  await p.getByRole('button', { name: /Stop live feed/ }).click(); await settle(p);
  ok('live feed stops', await p.getByRole('button', { name: /Start live feed/ }).count() > 0);
  await exceptions(p, 'live');

  console.log(results.join('\n'));
  console.log(errors.length ? `\n${errors.length} PROBLEM(S):\n` + errors.join('\n') : '\nALL CHECKS PASSED');
  await browser.close();
})();
