function rowsValid(bars) {
  if (!Array.isArray(bars) || bars.length === 0) throw Error("Missing daily bars");
  let previous = "";
  for (const row of bars) {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(row.date) || row.date <= previous) throw Error("Dates must be strictly increasing");
    for (const k of ["open", "low", "high", "close"]) {
      if (!Number.isFinite(row[k]) || row[k] <= 0) throw Error("Expected positive numeric OHLC");
    }
    if (row.low > Math.min(row.open, row.close) || row.high < Math.max(row.open, row.close)) throw Error("Inconsistent high/low");
    previous = row.date;
  }
}

function predict(input) {
  const {bars, session, previous_session} = input;
  rowsValid(bars);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(session) || !(previous_session < session) || bars.at(-1).date !== previous_session) throw Error("Wrong forecast origin");
  const history = bars.slice(-100);
  const result = {id:input.id, session, previous_session, version:"oc-sign-v1", p_up:null, base:null, history_days:history.length};
  if(history.length < 61) return {...result, reason:"needs 61 consecutive completed sessions"};
  const up = row => Number(row.close > row.open);
  const last = up(history.at(-1));
  const comparable = [];
  const outcomes = [];
  for(let i=1; i<history.length; i++) {
    const actual = up(history[i]);
    outcomes.push(actual);
    if(up(history[i-1]) === last) comparable.push(actual);
  }
  const rate = values => (1 + values.reduce((sum,value)=>sum+value,0))/(values.length+2);
  result.base = rate(outcomes);
  result.matches = comparable.length;
  if(comparable.length < 20) return {...result, reason:"fewer than 20 matching sessions"};
  result.p_up = rate(comparable);
  return result;
}

function score(input) {
  const {forecast:f, actual:a} = input;
  rowsValid([a]);
  if (!f || f.session !== a.date || f.id !== a.id || !f.id) throw Error("Forecast/actual mismatch");
  const actual_up = Number(a.close > a.open);
  const result = {id:f.id, session:f.session, version:f.version, actual_up,
    open_to_close:a.close/a.open-1, high_from_open:a.high/a.open-1, low_from_open:a.low/a.open-1,
    intraday_range:(a.high-a.low)/a.open, hit:null, brier:null, base_brier:null};
  if (f.p_up === null) return result;
  if (![f.p_up,f.base].every(v=>Number.isFinite(v)&&v>=0&&v<=1)) throw Error("Bad forecast probabilities");
  result.hit = f.p_up === 0.5 ? null : Number(Number(f.p_up>0.5)===actual_up);
  result.brier = (f.p_up-actual_up)**2;
  result.base_brier = (f.base-actual_up)**2;
  return result;
}
const fs = require("node:fs");
const [mode, file] = process.argv.slice(2);
try {
  if (!["predict","score"].includes(mode) || !file) throw Error("Use node scripts/session.cjs predict|score INPUT.json");
  const input = JSON.parse(fs.readFileSync(file,"utf8").replace(/^\uFEFF/,""));
  console.log(JSON.stringify(mode === "predict" ? predict(input) : score(input), null, 2));
} catch(error) {
  console.error(error.message);
  process.exitCode = 1;
}
