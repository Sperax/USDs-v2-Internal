"""
USDs protocol stats for a trailing window (default: last 30 full UTC days) on Arbitrum One. Read-only.

Run:
- brownie run scripts/usds_stats.py main --network arbitrum-one        # last 30 days
- brownie run scripts/usds_stats.py main 7 --network arbitrum-one      # last 7 days

Sections:
1. Supply      : avg / start / end / min / max USDs total supply, rebasing supply.
2. Mint/redeem : per collateral, users vs YieldReserve, fees, daily net flow.
3. Strategies  : deposits, withdrawals, avg allocated balance, accrued earnings, implied APR, daily averages.
4. Yield       : YieldReserve flows, harvest incentives, SPA buyback, dripper and rebase.

Output (reports/usds_stats/, gitignored): usds_stats_<start>_<end>.md (report, also printed), .json (full), _daily.csv.

Design:
- Window ends today 00:00 UTC: full days only, so reruns on the same day give the same numbers.
- Day boundary blocks via interpolation search on timestamps: few RPC calls per boundary.
- One eth_getLogs per chunk for all tracked contracts; chunk follows the provider's suggested range, halves otherwise.
- Snapshots (supply, strategy balances, pending interest) are archive eth_calls at boundary - 1: state at day end.
- Strategy earnings = harvested interest + harvest incentive + change in unharvested interest: accrual, not only harvests.
- Stablecoins counted at $1. Reward tokens priced via MasterPriceOracle at the end block when it has a feed.
- Addresses from deployed/arbitrum-one/deployment_data.json. Needs an archive RPC.
"""

import csv
import json
import os
import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from brownie import (
    AaveStrategy,
    CollateralManager,
    CompoundStrategy,
    Contract,
    Dripper,
    ERC20,
    FluidStrategy,
    MasterPriceOracle,
    SPABuyback,
    StargateStrategy,
    USDs,
    VaultCore,
    YieldReserve,
    web3,
)
from eth_utils import event_abi_to_log_topic
from web3._utils.events import get_event_data

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
DEFAULT_DAYS = 30
DEPLOYMENT_DATA = 'deployed/arbitrum-one/deployment_data.json'
OUT_DIR = 'reports/usds_stats'
LOG_RANGE_START = 2_000_000  # blocks per eth_getLogs (~5.8 days on Arbitrum), adapts to provider limits
LOG_RANGE_MAX = 10_000_000
WORKERS = 8  # parallel eth_calls for snapshots
STRATEGY_KEYS = ['aave_strategy', 'compound_strategy', 'fluid_strategy', 'stargate_strategy']
DAY = 86_400

# ---------------------------------------------------------------------------
# Contracts
# ---------------------------------------------------------------------------
with open(DEPLOYMENT_DATA) as _f:
    D = json.load(_f)

usds = Contract.from_abi('USDs', D['usds'], USDs.abi)
vault = Contract.from_abi('Vault', D['vault'], VaultCore.abi)
cm = Contract.from_abi('CM', D['collateral_manager'], CollateralManager.abi)
oracle = Contract.from_abi('MPO', D['master_price_oracle'], MasterPriceOracle.abi)
yield_reserve = Contract.from_abi('YieldReserve', D['yield_reserve'], YieldReserve.abi)
spa_buyback = Contract.from_abi('SPABuyback', D['spa_buyback'], SPABuyback.abi)
dripper = Contract.from_abi('Dripper', D['dripper'], Dripper.abi)
_STRATEGY_ABIS = {
    'aave_strategy': AaveStrategy.abi,
    'compound_strategy': CompoundStrategy.abi,
    'fluid_strategy': FluidStrategy.abi,
    'stargate_strategy': StargateStrategy.abi,
}
strategies = {k: Contract.from_abi(k, D[k], _STRATEGY_ABIS[k]) for k in STRATEGY_KEYS}

# Labels that differ from the on-chain symbol: USDC.e reports 'USDC' (would merge rows), USD₮0 is not ASCII
LABELS = {D['USDCe']: 'USDC.e', D['USDT']: 'USDT0'}
_tokens = {}


def token(addr):
    addr = web3.to_checksum_address(addr)
    if addr not in _tokens:
        t = Contract.from_abi('ERC20', addr, ERC20.abi)
        labels = {web3.to_checksum_address(k): v for k, v in LABELS.items()}
        _tokens[addr] = (labels.get(addr) or t.symbol(), t.decimals())
    return _tokens[addr]


def sym(addr):
    return token(addr)[0]


def units(addr, raw):
    return raw / 10 ** token(addr)[1]


def safe_call(fn, *args, block=None, default=0):
    try:
        return fn(*args, block_identifier=block)
    except Exception:
        return default


# ---------------------------------------------------------------------------
# Blocks
# ---------------------------------------------------------------------------
_ts_cache = {}


def block_ts(n):
    if n not in _ts_cache:
        _ts_cache[n] = web3.eth.get_block(n)['timestamp']
    return _ts_cache[n]


def first_block_at(ts, lo, hi):
    # Smallest block with timestamp >= ts. Invariant: ts(lo) < ts <= ts(hi).
    # Interpolation step, falls back to bisection when a step shrinks the range by less than half.
    bisect = False
    while hi - lo > 1:
        span = hi - lo
        if bisect:
            guess = (lo + hi) // 2
        else:
            tlo, thi = block_ts(lo), block_ts(hi)
            guess = lo + int((ts - tlo) * span / max(thi - tlo, 1))
        guess = min(max(guess, lo + 1), hi - 1)
        if block_ts(guess) < ts:
            lo = guess
        else:
            hi = guess
        bisect = (hi - lo) > span // 2
    return hi


def day_boundaries(days):
    # Boundary blocks for [end - days, end], end = today 00:00 UTC. Returns [(ts, block)] of length days + 1.
    end_ts = int(datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    stamps = [end_ts - (days - i) * DAY for i in range(days + 1)]
    head = web3.eth.block_number
    if block_ts(head) < end_ts:
        raise RuntimeError('RPC head is behind the window end')
    # Initial lower bound: guess ~4 blocks/s, step back until strictly before the window start
    lo = max(1, head - int((block_ts(head) - stamps[0]) * 5))
    while block_ts(lo) >= stamps[0]:
        lo = max(1, lo - (head - lo))
    out, hi = [], head
    for ts in stamps:
        b = first_block_at(ts, lo, hi)
        out.append((ts, b))
        lo = b - 1
    return out


def day_index(block, bounds):
    # Bucket i covers [bounds[i], bounds[i + 1])
    for i in range(len(bounds) - 1):
        if block < bounds[i + 1][1]:
            return i
    return len(bounds) - 2


# ---------------------------------------------------------------------------
# Logs
# ---------------------------------------------------------------------------
_SUGGESTED = re.compile(r'\[(0x[0-9a-fA-F]+),\s*(0x[0-9a-fA-F]+)\]')


def fetch_logs(addresses, start, end):
    logs, b, step = [], start, LOG_RANGE_START
    while b <= end:
        to = min(b + step - 1, end)
        try:
            logs += web3.eth.get_logs({'fromBlock': b, 'toBlock': to, 'address': addresses})
        except Exception as e:
            if to == b:
                raise
            m = _SUGGESTED.search(str(e))
            sugg = int(m.group(2), 16) - b + 1 if m and int(m.group(1), 16) == b else 0
            step = sugg if 0 < sugg < step else max(1, step // 2)
            continue
        print(f'  logs {b}..{to}: total {len(logs)}')
        b = to + 1
        step = min(step * 2, LOG_RANGE_MAX)
    return logs


def build_decoders():
    # {(address, topic0): event_abi}
    dec = {}
    contracts = [vault, yield_reserve, spa_buyback, dripper] + list(strategies.values())
    for c in contracts:
        for e in c.abi:
            if e.get('type') == 'event' and not e.get('anonymous'):
                dec[(c.address, event_abi_to_log_topic(e))] = e
    return dec, [c.address for c in contracts]


def decode_logs(logs, decoders):
    out = []
    for log in logs:
        if not log['topics']:
            continue
        addr = web3.to_checksum_address(log['address'])
        abi = decoders.get((addr, bytes(log['topics'][0])))
        if abi is None:
            continue
        ev = get_event_data(web3.codec, abi, log)
        out.append({'address': addr, 'event': ev['event'], 'block': ev['blockNumber'], 'args': dict(ev['args'])})
    return out


# ---------------------------------------------------------------------------
# Snapshots
# ---------------------------------------------------------------------------
def strategy_assets(bounds, events):
    # Assets per strategy: supported at either end of the window, or seen in its events
    collaterals = set(cm.getAllCollaterals(block_identifier=bounds[-1][1]))
    collaterals |= set(safe_call(cm.getAllCollaterals, block=bounds[0][1], default=[]))
    out = {}
    for k, s in strategies.items():
        assets = set()
        for c in collaterals:
            for _, b in (bounds[0], bounds[-1]):
                if safe_call(s.supportsCollateral, c, block=b, default=False):
                    assets.add(c)
        for e in events:
            if e['address'] == s.address and e['event'] in ('Deposit', 'Withdrawal', 'InterestCollected'):
                assets.add(e['args']['asset'])
        out[k] = sorted(web3.to_checksum_address(a) for a in assets)
    return out


def snapshot(block, assets):
    snap = {
        'block': block,
        'total_supply': usds.totalSupply(block_identifier=block) / 1e18,
        'non_rebasing_supply': usds.nonRebasingSupply(block_identifier=block) / 1e18,
        'strategies': {},
    }
    for k, s in strategies.items():
        snap['strategies'][k] = {
            a: {
                'balance': units(a, safe_call(s.checkBalance, a, block=block)),
                'pending_interest': units(a, safe_call(s.checkInterestEarned, a, block=block)),
            }
            for a in assets[k]
        }
    return snap


def balances(holder, token_addrs, block):
    return {sym(t): units(t, safe_call(ERC20_at(t).balanceOf, holder, block=block)) for t in token_addrs}


def ERC20_at(addr):
    return Contract.from_abi('ERC20', addr, ERC20.abi)


def price(addr, block):
    try:
        if not oracle.priceFeedExists(addr, block_identifier=block):
            return None
        p, prec = oracle.getPrice(addr, block_identifier=block)
        return p / prec
    except Exception:
        return None


def twa(values):
    # Time-weighted average over equal-length intervals (trapezoid)
    if len(values) < 2:
        return values[0] if values else 0
    return sum((values[i] + values[i + 1]) / 2 for i in range(len(values) - 1)) / (len(values) - 1)


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------
def supply_stats(snaps, events, days):
    ts = [s['total_supply'] for s in snaps]
    rebasing = [s['total_supply'] - s['non_rebasing_supply'] for s in snaps]
    rebased = sum(e['args']['rebaseAmt'] for e in events if e['event'] == 'RebasedUSDs') / 1e18
    avg_rebasing = twa(rebasing)
    return {
        'avg_total_supply': twa(ts),
        'start_total_supply': ts[0],
        'end_total_supply': ts[-1],
        'min_total_supply': min(ts),
        'max_total_supply': max(ts),
        'change': ts[-1] - ts[0],
        'avg_rebasing_supply': avg_rebasing,
        'avg_non_rebasing_supply': twa([s['non_rebasing_supply'] for s in snaps]),
        'rebased_usds': rebased,
        'rebase_count': sum(1 for e in events if e['event'] == 'RebasedUSDs'),
        'rebase_apr_pct': rebased / avg_rebasing * 365 / days * 100 if avg_rebasing else 0,
    }


def mint_redeem_stats(events, bounds):
    yr = yield_reserve.address
    ndays = len(bounds) - 1
    per = defaultdict(lambda: defaultdict(float))
    daily = [defaultdict(float) for _ in range(ndays)]
    wallets = {'Minted': set(), 'Redeemed': set()}
    for e in events:
        if e['address'] != vault.address or e['event'] not in ('Minted', 'Redeemed'):
            continue
        a = e['args']
        kind = 'mint' if e['event'] == 'Minted' else 'redeem'
        who = 'yr' if a['wallet'] == yr else 'user'
        c = sym(a['collateralAddr'])
        usds_amt, fee = a['usdsAmt'] / 1e18, a['feeAmt'] / 1e18
        row = per[c]
        row[f'{kind}_count_{who}'] += 1
        row[f'{kind}_usds_{who}'] += usds_amt
        row[f'{kind}_collateral'] += units(a['collateralAddr'], a['collateralAmt'])
        row[f'{kind}_fee'] += fee
        if who == 'user':
            wallets[e['event']].add(a['wallet'])
        d = daily[day_index(e['block'], bounds)]
        d[f'{kind}_usds'] += usds_amt
        d[f'{kind}_fee'] += fee
    totals = defaultdict(float)
    for row in per.values():
        for k, v in row.items():
            totals[k] += v
    totals['mint_usds'] = totals['mint_usds_user'] + totals['mint_usds_yr']
    totals['redeem_usds'] = totals['redeem_usds_user'] + totals['redeem_usds_yr']
    totals['net_usds'] = totals['mint_usds'] - totals['redeem_usds']
    totals['unique_minters'] = len(wallets['Minted'])
    totals['unique_redeemers'] = len(wallets['Redeemed'])
    totals['avg_daily_mint_usds'] = totals['mint_usds'] / ndays
    totals['avg_daily_redeem_usds'] = totals['redeem_usds'] / ndays
    ints = lambda d: {k: int(v) if 'count' in k else v for k, v in d.items()}  # noqa: E731
    return {'totals': ints(totals), 'per_collateral': {k: ints(v) for k, v in per.items()}, 'daily': daily}


def strategy_stats(snaps, events, assets, bounds, days):
    ndays = len(bounds) - 1
    out, daily = {}, [defaultdict(float) for _ in range(ndays)]
    for k, s in strategies.items():
        ev = [e for e in events if e['address'] == s.address]
        rows = {}
        for a in assets[k]:
            sa = sym(a)

            def flow(name, key, ev=ev, a=a):
                return [e for e in ev if e['event'] == name and e['args'].get(key) == a]

            deposits = flow('Deposit', 'asset')
            withdrawals = flow('Withdrawal', 'asset')
            harvested = flow('InterestCollected', 'asset')
            incentive = flow('HarvestIncentiveCollected', 'token')
            bal = [sn['strategies'][k][a]['balance'] for sn in snaps]
            pend = [sn['strategies'][k][a]['pending_interest'] for sn in snaps]
            dep = sum(units(a, e['args']['amount']) for e in deposits)
            wd = sum(units(a, e['args']['amount']) for e in withdrawals)
            harv = sum(units(a, e['args']['amount']) for e in harvested)
            inc = sum(units(a, e['args']['amount']) for e in incentive)
            earned = harv + inc + pend[-1] - pend[0]
            avg_bal = twa(bal)
            if not (dep or wd or harv or any(bal) or any(pend)):
                continue
            rows[sa] = {
                'deposits': dep,
                'deposit_count': len(deposits),
                'withdrawals': wd,
                'withdrawal_count': len(withdrawals),
                'net_flow': dep - wd,
                'start_balance': bal[0],
                'end_balance': bal[-1],
                'avg_balance': avg_bal,
                'harvested_interest': harv,
                'harvest_incentive': inc,
                'pending_start': pend[0],
                'pending_end': pend[-1],
                'earned': earned,
                'avg_daily_earned': earned / ndays,
                'avg_daily_deposit': dep / ndays,
                'apr_pct': earned / avg_bal * 365 / days * 100 if avg_bal else 0,
            }
            # Daily accrual per strategy: pending delta + harvested that day
            per_day = defaultdict(float)
            for e in harvested + incentive:
                per_day[day_index(e['block'], bounds)] += units(a, e['args']['amount'])
            for i in range(ndays):
                daily[i][f'{k}_earned'] += pend[i + 1] - pend[i] + per_day[i]
                daily[i][f'{k}_balance'] += bal[i + 1]
            for e in deposits:
                daily[day_index(e['block'], bounds)][f'{k}_deposits'] += units(a, e['args']['amount'])
        rewards = defaultdict(float)
        for e in ev:
            if e['event'] == 'RewardTokenCollected':
                rewards[e['args']['rwdToken']] += e['args']['amount']
        out[k] = {
            'address': s.address,
            'harvest_incentive_rate_bps': safe_call(s.harvestIncentiveRate, block=bounds[-1][1]),
            'assets': rows,
            'reward_tokens_collected': {sym(t): units(t, v) for t, v in rewards.items()},
        }
    tot = defaultdict(float)
    for st in out.values():
        for r in st['assets'].values():
            for f in ('deposits', 'withdrawals', 'net_flow', 'start_balance', 'end_balance', 'avg_balance',
                      'harvested_interest', 'harvest_incentive', 'earned'):
                tot[f] += r[f]
    tot['avg_daily_deposit'] = tot['deposits'] / ndays
    tot['avg_daily_earned'] = tot['earned'] / ndays
    tot['apr_pct'] = tot['earned'] / tot['avg_balance'] * 365 / days * 100 if tot['avg_balance'] else 0
    return {'totals': dict(tot), 'per_strategy': out, 'daily': daily}


def yield_stats(events, bounds, days):
    # State before each boundary block, consistent with logs over [start, end - 1]
    start_b, end_b = bounds[0][1] - 1, bounds[-1][1] - 1
    yr, bb = yield_reserve.address, spa_buyback.address
    by = defaultdict(list)
    for e in events:
        by[(e['address'], e['event'])].append(e['args'])

    # YieldReserve inflows from strategies
    interest_in, rewards_in = defaultdict(float), defaultdict(float)
    for s in strategies.values():
        for a in by[(s.address, 'InterestCollected')]:
            if a['recipient'] == yr:
                interest_in[sym(a['asset'])] += units(a['asset'], a['amount'])
        for a in by[(s.address, 'RewardTokenCollected')]:
            if a['recipient'] == yr:
                rewards_in[a['rwdToken']] += a['amount']
    reward_value = 0.0
    rewards_out = {}
    for t, raw in rewards_in.items():
        amt, p = units(t, raw), price(t, end_b)
        rewards_out[sym(t)] = {'amount': amt, 'usd_price_end': p, 'usd_value': amt * p if p else None}
        reward_value += amt * p if p else 0

    sent = by[(yr, 'USDsSent')]
    to_bb = sum(a['toBuyback'] for a in sent) / 1e18
    to_dr = sum(a['toDripper'] for a in sent) / 1e18
    swaps = defaultdict(lambda: {'count': 0, 'amount_in': 0.0, 'amount_out': 0.0})
    for a in by[(yr, 'Swapped')]:
        key = f"{sym(a['srcToken'])}->{sym(a['dstToken'])}"
        swaps[key]['count'] += 1
        swaps[key]['amount_in'] += units(a['srcToken'], a['amountIn'])
        swaps[key]['amount_out'] += units(a['dstToken'], a['amountOut'])
    withdrawn = defaultdict(float)
    for a in by[(yr, 'Withdrawn')]:
        withdrawn[sym(a['token'])] += units(a['token'], a['amount'])
    withdrawn = dict(withdrawn)
    yr_mints = [e['args'] for e in events if e['event'] == 'Minted' and e['args']['wallet'] == yr]
    collaterals = list(cm.getAllCollaterals(block_identifier=end_b))
    yr_tokens = collaterals + [usds.address] + list(rewards_in)

    yield_reserve_out = {
        'buyback_percentage_bps': safe_call(yield_reserve.buybackPercentage, block=end_b),
        'interest_received': dict(interest_in),
        'interest_received_usd': sum(interest_in.values()),
        'rewards_received': rewards_out,
        'rewards_received_usd': reward_value,
        'usds_minted_from_yield': sum(a['usdsAmt'] for a in yr_mints) / 1e18,
        'usds_minted_count': len(yr_mints),
        'usds_sent_to_buyback': to_bb,
        'usds_sent_to_dripper': to_dr,
        'usds_sent_events': len(sent),
        'swaps': dict(swaps),
        'withdrawn': withdrawn,
        'balances_start': {k: v for k, v in balances(yr, yr_tokens, start_b).items() if v},
        'balances_end': {k: v for k, v in balances(yr, yr_tokens, end_b).items() if v},
    }

    # Harvest incentives (commission paid to harvesters)
    commission = defaultdict(lambda: defaultdict(float))
    harvesters = defaultdict(float)
    for k, s in strategies.items():
        for a in by[(s.address, 'HarvestIncentiveCollected')]:
            amt = units(a['token'], a['amount'])
            commission[k][sym(a['token'])] += amt
            harvesters[a['harvestor']] += amt
    harvest_out = {
        'per_strategy': {k: dict(v) for k, v in commission.items()},
        'total_tokens': sum(sum(v.values()) for v in commission.values()),
        'per_harvester': dict(harvesters),
    }

    # SPA buyback
    bought = by[(bb, 'BoughtBack')]
    spa_in = sum(a['spaAmount'] for a in bought) / 1e18
    usds_out = sum(a['usdsAmount'] for a in bought) / 1e18
    fees = [e['args']['feeAmt'] for e in events if e['event'] in ('Minted', 'Redeemed') and e['address'] == vault.address]
    buyback_out = {
        'reward_percentage_bps': safe_call(spa_buyback.rewardPercentage, block=end_b),
        'buyback_count': len(bought),
        'unique_sellers': len({a['senderOfSPA'] for a in bought}),
        'spa_bought': spa_in,
        'usds_paid': usds_out,
        'avg_spa_price': usds_out / spa_in if spa_in else 0,
        'spa_rewarded_vespa': sum(a['spaAmount'] for a in by[(bb, 'SPARewarded')]) / 1e18,
        'spa_burned': sum(a['spaAmount'] for a in by[(bb, 'SPABurned')]) / 1e18,
        'usds_in_from_yield_reserve': to_bb,
        'usds_in_from_fees': sum(fees) / 1e18,
        'usds_balance_start': units(usds.address, safe_call(usds.balanceOf, bb, block=start_b)),
        'usds_balance_end': units(usds.address, safe_call(usds.balanceOf, bb, block=end_b)),
    }

    dripper_out = {
        'usds_added': sum(a['_amount'] for a in by[(dripper.address, 'USDsAdded')]) / 1e18,
        'usds_collected_to_vault': sum(a['amount'] for a in by[(dripper.address, 'Collected')]) / 1e18,
        'usds_balance_start': units(usds.address, safe_call(usds.balanceOf, dripper.address, block=start_b)),
        'usds_balance_end': units(usds.address, safe_call(usds.balanceOf, dripper.address, block=end_b)),
        'drip_duration_days': safe_call(dripper.dripDuration, block=end_b) / DAY,
    }
    return {'yield_reserve': yield_reserve_out, 'harvest_incentives': harvest_out, 'buyback': buyback_out,
            'dripper': dripper_out}


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
def fmt(v):
    if isinstance(v, bool) or v is None:
        return str(v)
    if isinstance(v, int):
        return f'{v:,}'
    if isinstance(v, float):
        return f'{v:.4g}' if 0 < abs(v) < 1 else f'{v:,.2f}'
    return str(v)


def md_table(title, rows, cols=None, label=''):
    # rows: {name: {col: value}} -> one row per name; {name: value} -> metric/value table
    out = [f'### {title}', '']
    if not rows:
        return out + ['_none_', '']
    if not isinstance(next(iter(rows.values())), dict):
        out += ['| Metric | Value |', '|---|---:|']
        out += [f'| {k} | {fmt(v)} |' for k, v in rows.items()]
        return out + ['']
    cols = cols or list(dict.fromkeys(c for r in rows.values() for c in r))
    out += [f"| {label} | " + ' | '.join(cols) + ' |', '|---|' + '---:|' * len(cols)]
    out += [f'| {n} | ' + ' | '.join(fmt(r.get(c, 0)) for c in cols) + ' |' for n, r in rows.items()]
    return out + ['']


def render_md(res):
    m, sup, mr, st, y = res['meta'], res['supply'], res['mint_redeem'], res['strategies'], res['yield']
    t, stt, yr, bb = mr['totals'], st['totals'], y['yield_reserve'], y['buyback']
    L = [
        f"# USDs stats: {m['start_utc'][:10]} to {m['end_utc'][:10]} ({m['days']} days)",
        '',
        f"- Blocks: {m['start_block']}..{m['end_block']} (Arbitrum One)",
        f"- Generated: {m['generated_at'][:19]} UTC",
        '- Stablecoins at $1; strategy earnings = harvested + harvest incentive + change in unharvested interest',
        '',
    ]
    L += md_table('Headline', {
        'Avg total supply (USDs)': sup['avg_total_supply'],
        'Supply change': sup['change'],
        'Minted (USDs)': t.get('mint_usds', 0),
        'Redeemed (USDs)': t.get('redeem_usds', 0),
        'Net mint (USDs)': t.get('net_usds', 0),
        'Mint + redeem fees (USDs)': t.get('mint_fee', 0) + t.get('redeem_fee', 0),
        'Avg strategy balance': stt.get('avg_balance', 0),
        'Strategy deposits': stt.get('deposits', 0),
        'Strategy earnings': stt.get('earned', 0),
        'Avg daily strategy earnings': stt.get('avg_daily_earned', 0),
        'Strategy APR %': stt.get('apr_pct', 0),
        'Harvest commissions': y['harvest_incentives']['total_tokens'],
        'Yield to buyback (USDs)': yr['usds_sent_to_buyback'],
        'Yield to dripper (USDs)': yr['usds_sent_to_dripper'],
        'SPA bought back': bb['spa_bought'],
        'SPA burned': bb['spa_burned'],
        'Rebased to holders (USDs)': sup['rebased_usds'],
        'Rebase APR %': sup['rebase_apr_pct'],
    })
    L += ['## 1. Supply', ''] + md_table('Supply (USDs)', sup)
    L += ['## 2. Mint vs redeem', '']
    L += md_table('Totals (USDs)', {k: t[k] for k in (
        'mint_count_user', 'mint_usds_user', 'mint_count_yr', 'mint_usds_yr', 'mint_usds', 'redeem_count_user',
        'redeem_usds_user', 'redeem_usds', 'net_usds', 'mint_fee', 'redeem_fee', 'avg_daily_mint_usds',
        'avg_daily_redeem_usds', 'unique_minters', 'unique_redeemers') if k in t})
    L += md_table('Per collateral', mr['per_collateral'], [
        'mint_count_user', 'mint_usds_user', 'mint_usds_yr', 'redeem_count_user', 'redeem_usds_user',
        'mint_fee', 'redeem_fee'], 'Collateral')
    L += ['## 3. Strategies', ''] + md_table('Totals', stt)
    rows = {f"{k.replace('_strategy', '')}:{a}": r
            for k, s in st['per_strategy'].items() for a, r in s['assets'].items()}
    L += md_table('Per strategy / asset', rows, [
        'avg_balance', 'start_balance', 'end_balance', 'deposits', 'withdrawals', 'harvested_interest',
        'harvest_incentive', 'earned', 'avg_daily_earned', 'avg_daily_deposit', 'apr_pct'], 'Strategy:asset')
    L += md_table('Harvest incentive rate (bps)',
                  {k: s['harvest_incentive_rate_bps'] for k, s in st['per_strategy'].items()})
    L += md_table('Reward tokens collected', {k: s['reward_tokens_collected']
                                              for k, s in st['per_strategy'].items() if s['reward_tokens_collected']},
                  label='Strategy')
    L += ['## 4. Yield, harvest commissions, buyback', '']
    L += md_table('YieldReserve', {k: v for k, v in yr.items() if not isinstance(v, dict)})
    L += md_table('YieldReserve: interest received', yr['interest_received'])
    L += md_table('YieldReserve: reward tokens received', yr['rewards_received'], label='Token')
    L += md_table('YieldReserve: swaps', yr['swaps'], label='Pair')
    L += md_table('YieldReserve: withdrawn', yr['withdrawn'])
    L += md_table('YieldReserve: balances start', yr['balances_start'])
    L += md_table('YieldReserve: balances end', yr['balances_end'])
    L += md_table('Harvest commissions per strategy', y['harvest_incentives']['per_strategy'], label='Strategy')
    L += md_table('Harvest commissions per harvester', y['harvest_incentives']['per_harvester'])
    L += md_table('SPA buyback', bb)
    L += md_table('Dripper', y['dripper'])
    L += ['## 5. Daily', '']
    cols = ['total_supply_end', 'mint_usds', 'redeem_usds', 'net_usds', 'strategy_balance', 'strategy_deposits',
            'strategy_earned']
    L += md_table('Daily', {d['date']: d for d in res['daily']}, cols, 'Date')
    return '\n'.join(L)


def save(res, md):
    os.makedirs(OUT_DIR, exist_ok=True)
    base = os.path.join(OUT_DIR, f"usds_stats_{res['meta']['start_utc'][:10]}_{res['meta']['end_utc'][:10]}")
    with open(base + '.json', 'w') as f:
        json.dump(res, f, indent=2, default=str)
    with open(base + '.md', 'w') as f:
        f.write(md + '\n')
    keys = list(dict.fromkeys(k for d in res['daily'] for k in d))
    with open(base + '_daily.csv', 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=keys, restval=0)
        w.writeheader()
        w.writerows(res['daily'])
    print(f'\nSaved:\n  {base}.md\n  {base}.json\n  {base}_daily.csv')


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main(days=DEFAULT_DAYS):
    days = int(days)
    t0 = time.time()
    print(f'Finding day boundary blocks for last {days} days...')
    bounds = day_boundaries(days)
    start_b, end_b = bounds[0][1], bounds[-1][1]
    print(f'  blocks {start_b}..{end_b}')

    print('Fetching logs...')
    decoders, addresses = build_decoders()
    events = decode_logs(fetch_logs(addresses, start_b, end_b - 1), decoders)
    print(f'  {len(events)} decoded events')

    assets = strategy_assets(bounds, events)
    print(f'Taking {len(bounds)} snapshots...')
    with ThreadPoolExecutor(WORKERS) as ex:
        snaps = list(ex.map(lambda b: snapshot(b[1] - 1, assets), bounds))

    mr = mint_redeem_stats(events, bounds)
    st = strategy_stats(snaps, events, assets, bounds, days)
    daily = []
    for i in range(days):
        row = {
            'date': datetime.fromtimestamp(bounds[i][0], timezone.utc).strftime('%Y-%m-%d'),
            'start_block': bounds[i][1],
            'total_supply_end': snaps[i + 1]['total_supply'],
        }
        row.update(mr['daily'][i])
        row['net_usds'] = row.get('mint_usds', 0) - row.get('redeem_usds', 0)
        row.update(st['daily'][i])
        for f in ('balance', 'deposits', 'earned'):
            row[f'strategy_{f}'] = sum(v for k, v in st['daily'][i].items() if k.endswith(f'_{f}'))
        daily.append(row)
    mr.pop('daily')
    st.pop('daily')

    res = {
        'meta': {
            'days': days,
            'start_utc': datetime.fromtimestamp(bounds[0][0], timezone.utc).isoformat(),
            'end_utc': datetime.fromtimestamp(bounds[-1][0], timezone.utc).isoformat(),
            'start_block': start_b,
            'end_block': end_b,
            'generated_at': datetime.now(timezone.utc).isoformat(),
        },
        'supply': supply_stats(snaps, events, days),
        'mint_redeem': mr,
        'strategies': st,
        'yield': yield_stats(events, bounds, days),
        'daily': daily,
    }
    md = render_md(res)
    print('\n' + md)
    save(res, md)
    print(f'Done in {time.time() - t0:.0f}s')
    return res
