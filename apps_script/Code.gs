const DEFAULT_REPORT_BASE_URL = 'https://mint-scraper.fly.dev';
const ALLOWED_JOB_TYPES = ['scrape', 'generate'];
const ALLOWED_LAUNCH_PATHS = [
  '/',
  '/plaid/connect',
  '/plaid/connections',
  '/plaid/review',
  '/reports/spend_profile.html',
  '/reports/outliers.csv',
];
const SETTINGS_SHEET_NAME = 'Settings';
const DEFAULT_FRESHNESS_WINDOW_SECONDS = 900;

function onOpen() {
  SpreadsheetApp.getUi()
    .createMenu('Mint Tools')
    .addItem('Open Job Sidebar', 'showMintSidebar')
    .addToUi();
}

function showMintSidebar() {
  const html = HtmlService.createHtmlOutputFromFile('Sidebar')
    .setTitle('Mint Jobs');
  SpreadsheetApp.getUi().showSidebar(html);
}

function getReportBaseUrl_() {
  const configured = PropertiesService.getScriptProperties().getProperty('REPORT_BASE_URL');
  const raw = (configured || DEFAULT_REPORT_BASE_URL).trim();
  return raw.replace(/\/+$/, '');
}

function getReportToken_() {
  const token = PropertiesService.getScriptProperties().getProperty('REPORT_TOKEN');
  if (!token) {
    throw new Error('Missing REPORT_TOKEN script property');
  }
  return token;
}

function validateJobType_(jobType) {
  if (ALLOWED_JOB_TYPES.indexOf(jobType) === -1) {
    throw new Error('Unsupported job type: ' + String(jobType));
  }
  return jobType;
}

function fetchJson_(url, options) {
  let response;
  try {
    response = UrlFetchApp.fetch(url, options);
  } catch (err) {
    return {
      ok: false,
      code: 0,
      payload: { error: err && err.message ? err.message : String(err) },
    };
  }

  const code = response.getResponseCode();
  const body = response.getContentText();
  let payload;
  try {
    payload = JSON.parse(body);
  } catch (err) {
    payload = { raw: body ? body.slice(0, 500) : '' };
  }

  return {
    ok: code >= 200 && code < 300,
    code: code,
    payload: payload,
  };
}

function startJob(jobType) {
  const validType = validateJobType_(jobType);
  const token = getReportToken_();
  const endpoint = validType === 'scrape' ? '/scrape' : '/generate';
  const url = getReportBaseUrl_() + endpoint;

  const result = fetchJson_(url, {
    method: 'post',
    headers: { 'X-Report-Token': token },
    muteHttpExceptions: true,
  });
  result.jobType = validType;
  return result;
}

function getJobStatus(jobType) {
  const validType = validateJobType_(jobType);
  const token = getReportToken_();
  const endpoint = validType === 'scrape' ? '/scrape/status' : '/generate/status';
  const url = getReportBaseUrl_() + endpoint;

  const result = fetchJson_(url, {
    method: 'get',
    headers: { 'X-Report-Token': token },
    muteHttpExceptions: true,
  });
  result.jobType = validType;
  return result;
}

function getLaunchUrl(targetPath) {
  const path = targetPath || '/';
  if (ALLOWED_LAUNCH_PATHS.indexOf(path) === -1) {
    throw new Error('Unsupported launch target: ' + String(path));
  }
  const token = getReportToken_();
  const baseUrl = getReportBaseUrl_();
  const result = fetchJson_(baseUrl + '/auth/launch', {
    method: 'post',
    contentType: 'application/json',
    headers: { 'X-Report-Token': token },
    payload: JSON.stringify({ next: path }),
    muteHttpExceptions: true,
  });

  if (result.ok && result.payload && result.payload.url) {
    return String(result.payload.url);
  }

  const errorMessage =
    (result.payload && result.payload.error) ||
    'Could not create launch session (HTTP ' + result.code + ')';
  throw new Error(errorMessage);
}

function getPlaidConnectUrl() {
  return getLaunchUrl('/plaid/connect');
}

function getPlaidConnectionsUrl() {
  return getLaunchUrl('/plaid/connections');
}

function getSheetDashboardState() {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const sheet = ss ? ss.getSheetByName(SETTINGS_SHEET_NAME) : null;
  if (!sheet) {
    return {
      found: false,
      freshnessWindowSeconds: DEFAULT_FRESHNESS_WINDOW_SECONDS,
    };
  }

  const scrapeCells = sheet.getRange('D2:D5').getDisplayValues();
  const reportCells = sheet.getRange('F1:F6').getDisplayValues();

  // remote.UpdateGoogleSheet writes pd.DataFrame([today_string, hostname]) at D2,
  // placing column header "0" in D2, formatted date in D3, host in D4, ISO UTC in D5.
  const d2Value = String(scrapeCells[0][0] || '').trim();
  const d3Value = String(scrapeCells[1][0] || '').trim();
  const d4Value = String(scrapeCells[2][0] || '').trim();
  const lastScrapeDisplay = d2Value === '0' ? d3Value : d2Value;
  const lastScrapeHost = d2Value === '0' ? d4Value : d3Value;
  const lastScrapeIso = String(scrapeCells[3][0] || '').trim();

  const reportUrlRaw = String(reportCells[0][0] || '').trim();
  const outlierUrlRaw = String(reportCells[1][0] || '').trim();
  const reportGeneratedAt = String(reportCells[2][0] || '').trim();
  const reportStatus = String(reportCells[3][0] || '').trim();
  const reportSource = String(reportCells[4][0] || '').trim();
  const reportError = String(reportCells[5][0] || '').trim();

  let scrapeAgeSeconds = null;
  let isFresh = false;
  if (lastScrapeIso) {
    const parsed = Date.parse(lastScrapeIso);
    if (!isNaN(parsed)) {
      scrapeAgeSeconds = Math.max(0, Math.floor((Date.now() - parsed) / 1000));
      isFresh = scrapeAgeSeconds <= DEFAULT_FRESHNESS_WINDOW_SECONDS;
    }
  }

  return {
    found: true,
    lastScrapeDisplay: lastScrapeDisplay,
    lastScrapeHost: lastScrapeHost,
    lastScrapeIso: lastScrapeIso,
    scrapeAgeSeconds: scrapeAgeSeconds,
    isFresh: isFresh,
    freshnessWindowSeconds: DEFAULT_FRESHNESS_WINDOW_SECONDS,
    hasReport: Boolean(reportUrlRaw),
    hasOutliers: Boolean(outlierUrlRaw),
    reportGeneratedAt: reportGeneratedAt,
    reportStatus: reportStatus,
    reportSource: reportSource,
    reportError: reportError,
  };
}
