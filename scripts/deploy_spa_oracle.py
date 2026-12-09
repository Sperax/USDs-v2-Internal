"""
Deploy the DIA-only SPAOracle and build the Safe batch that points MasterPriceOracle's SPA feed at it.

Entry points (`brownie run scripts/deploy_spa_oracle.py <fn> --network <net>`):
- simulate          : anvil fork (arbitrum-main-fork-anvil). Deploys from a funded fork account, impersonates the
                      Safe to run MasterPriceOracle.updateTokenPriceFeed, runs every check, plus a stale-feed check.
- deploy            : live (arbitrum-one). Deploys, transfers ownership to the Safe, saves the artifact,
                      writes the Safe batch JSON.
- build_safe_batch  : live. Writes the Safe batch for an already deployed oracle (ORACLE_ADDR env var, or the
                      deployment_data.json key below).
- validate          : any network. Read-only checks of a deployed oracle (ORACLE_ADDR or deployment_data.json),
                      plus the MasterPriceOracle wiring and consumers once the Safe batch has executed.

Safe batch = one call: MasterPriceOracle.updateTokenPriceFeed(SPA, newSpaOracle, getPrice() calldata).
The previous SPAOracle stays deployed, unread; its address is in the batch description for rollback.
"""

import os
import time

from brownie import Contract, MasterPriceOracle, SPABuyback, SPAOracle, accounts, chain, network, web3

from .configurations import USDS, USDS_OWNER_ADDR
from .utils import Action, get_tx_info, get_user, load_deployment_data, print_dict, save_deployment_artifacts, write_batch

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
SAFE = USDS_OWNER_ADDR
CHAIN_ID = '42161'
DIA_ORACLE = '0xDe3112E62c1aA59f91725A344D560753dFF053ba'
DIA_KEY = 'SPA/USD'
DIA_PRECISION = 10**18
PRICE_PRECISION = 10**8
MAX_TIME_THRESHOLD = 25 * 3600  # DIA heartbeat 24h + 1h buffer
MAX_PRICE_JUMP = 0.25  # fail validation if new SPA price moves more than 25% vs the current feed
DEPLOYMENT_KEY = 'spa_oracle'  # key in deployed/<network>/deployment_data.json
PUBLISH_SRC = False

DIA_ABI = [{
    'name': 'getValue', 'type': 'function', 'stateMutability': 'view',
    'inputs': [{'name': 'key', 'type': 'string'}],
    'outputs': [{'name': 'price', 'type': 'uint128'}, {'name': 'lastUpdateTime', 'type': 'uint128'}],
}]

D = load_deployment_data()
SPA = web3.to_checksum_address(D['SPA'])
mpo = MasterPriceOracle.at(D['master_price_oracle'])
spa_buyback = Contract.from_abi('SPABuyback', D['spa_buyback'], SPABuyback.abi)  # proxy, so from_abi
dia = Contract.from_abi('DIAOracle', DIA_ORACLE, DIA_ABI)


def line(title=''):
    print('-' * 100)
    if title:
        print(title)
        print('-' * 100)


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------
def dia_value():
    price, updated = dia.getValue(DIA_KEY)
    return price, updated, web3.eth.get_block('latest').timestamp - updated


def current_feed():
    source, data = mpo.tokenPriceFeed(SPA)
    try:
        price = tuple(mpo.getPrice(SPA))
    except Exception as e:
        price = f'getPrice reverted: {str(e)[:80]}'
    return {'source': source, 'msgData': web3.to_hex(data), 'price': price}


def print_state(label):
    line(f'{label}: MasterPriceOracle feed for SPA {SPA}')
    print_dict('feed', current_feed())
    price, _, age = dia_value()
    print_dict('DIA', {'oracle': DIA_ORACLE, 'price (1e18)': price, 'usd': price / DIA_PRECISION, 'age_s': age})


def expected_price():
    price, _, _ = dia_value()
    return price * PRICE_PRECISION // DIA_PRECISION


# ---------------------------------------------------------------------------
# Deploy and validate
# ---------------------------------------------------------------------------
def oracle_checks(oracle, owner):
    """Checks on the oracle itself, independent of MasterPriceOracle."""
    _, _, age = dia_value()
    got = tuple(oracle.getPrice())
    exp = (expected_price(), PRICE_PRECISION)
    return [
        (f'DIA_ORACLE == {DIA_ORACLE}', oracle.DIA_ORACLE() == DIA_ORACLE),
        (f'DIA_KEY == {DIA_KEY}', oracle.DIA_KEY() == DIA_KEY),
        (f'diaMaxTimeThreshold == {MAX_TIME_THRESHOLD}', oracle.diaMaxTimeThreshold() == MAX_TIME_THRESHOLD),
        (f'owner == {owner}', oracle.owner() == owner),
        (f'DIA feed age {age}s <= {MAX_TIME_THRESHOLD}s', age <= MAX_TIME_THRESHOLD),
        (f'getPrice == DIA price scaled to 1e8 {exp}, got {got}', got == exp),
    ]


def report(checks):
    line('Checks')
    ok = True
    for name, passed in checks:
        ok &= passed
        print(f"{'PASS' if passed else 'FAIL':<6}{name}")
    print()
    return ok


def deploy_oracle(deployer):
    oracle = SPAOracle.deploy({'from': deployer}, publish_source=PUBLISH_SRC)
    print(f'\nSPAOracle deployed at {oracle.address}')
    tx = oracle.transferOwnership(SAFE, {'from': deployer})
    print(f'ownership transferred to Safe {SAFE}\n')
    if not report(oracle_checks(oracle, SAFE)):
        raise SystemExit('deployed oracle failed checks')
    return oracle, tx


def load_oracle():
    addr = os.environ.get('ORACLE_ADDR') or D.get(DEPLOYMENT_KEY)
    if not addr:
        raise SystemExit(f'Set ORACLE_ADDR or add "{DEPLOYMENT_KEY}" to deployed/{network.show_active()}/deployment_data.json')
    return SPAOracle.at(addr)


def plan(oracle, previous_source):
    data = oracle.getPrice.encode_input()
    return [Action(mpo, 'updateTokenPriceFeed', [SPA, oracle.address, data],
                   f'point MasterPriceOracle SPA feed at DIA-only SPAOracle {oracle.address} '
                   f'(previous source {previous_source}, keep for rollback)')]


def preflight(oracle):
    """Checks that hold on live and on a fork. The eth_call from the Safe proves the Safe tx would succeed."""
    if mpo.owner() != SAFE:
        raise SystemExit(f'MasterPriceOracle owner is {mpo.owner()}, expected the Safe {SAFE}')
    if oracle.owner() != SAFE:
        raise SystemExit(f'SPAOracle owner is {oracle.owner()}, expected the Safe {SAFE}')
    acts = plan(oracle, mpo.tokenPriceFeed(SPA)[0])
    mpo.updateTokenPriceFeed.call(*acts[0].args, {'from': SAFE})  # reverts here if the Safe tx would revert
    print('preflight ok: owners are the Safe, updateTokenPriceFeed eth_call from the Safe succeeds\n')
    return acts


def _try(name, fn, ok):
    try:
        v = fn()
        return (f'{name}: {v}', ok(v))
    except Exception as e:
        return (f'{name} reverted: {str(e)[:80]}', False)


def wiring_checks(oracle, old_price=None):
    """Checks on MasterPriceOracle and its SPA consumer, once the Safe batch has executed."""
    source, data = mpo.tokenPriceFeed(SPA)
    price = tuple(mpo.getPrice(SPA))
    checks = [
        ('MPO source == new SPAOracle', source == oracle.address),
        ('MPO msgData == getPrice()', web3.to_hex(data) == oracle.getPrice.encode_input()),
        (f'MPO getPrice(SPA) == oracle.getPrice(), got {price}', price == tuple(oracle.getPrice())),
    ]
    if old_price:
        jump = price[0] * old_price[1] / (old_price[0] * price[1]) - 1
        checks.append((f'price move vs previous feed {jump:+.2%} within +/-{MAX_PRICE_JUMP:.0%}', abs(jump) <= MAX_PRICE_JUMP))
    # SPABuyback: USDs out = SPA value / USDs price
    usds_price = mpo.getPrice(USDS)
    exp = 10**24 * price[0] * usds_price[1] // (usds_price[0] * price[1])
    checks.append(_try(f'SPABuyback.getUsdsOutForSpa(1e6 SPA) == {exp / 1e18:.6f} USDs',
                       lambda: spa_buyback.getUsdsOutForSpa(10**24), lambda v: v == exp))
    return checks


def _expect_revert(name, fn, error):
    selector = web3.keccak(text=f'{error}()')[:4].hex().removeprefix('0x')
    try:
        return (f'{name}: did not revert, got {fn()}', False)
    except Exception as e:
        msg = str(e)
        return (f'{name}: {msg[:60]}', error in msg or selector in msg)


def stale_checks(oracle):
    """Fork only: once the DIA price is older than the max age, the SPA feed must revert."""
    _, _, age = dia_value()
    # raw anvil RPC: brownie's anvil backend sends a bad timestamp to evm_mine
    rpc = web3.provider.make_request
    snap = rpc('evm_snapshot', [])['result']
    rpc('evm_increaseTime', [MAX_TIME_THRESHOLD - age + 1])
    rpc('evm_mine', [])
    checks = [
        _expect_revert('DIA price older than 25h: SPAOracle.getPrice reverts PriceTooOld', oracle.getPrice, 'PriceTooOld'),
        # MasterPriceOracle wraps any source revert in UnableToFetchPriceFeed(token)
        _expect_revert('DIA price older than 25h: MPO getPrice(SPA) reverts UnableToFetchPriceFeed',
                       lambda: mpo.getPrice(SPA), 'UnableToFetchPriceFeed'),
    ]
    rpc('evm_revert', [snap])
    return checks


def _batch_path():
    return os.path.join('deployed', network.show_active(),
                        f"Safe_batch_spa_oracle_dia_{time.strftime('%m-%d-%Y_%H-%M-%S')}.json")


def _write(acts):
    path = _batch_path()
    write_batch('USDs: SPA oracle -> DIA only', acts, path, SAFE, CHAIN_ID, f'Built at block {chain.height}.')
    print(f'Safe Transaction Builder batch written to: {path}')
    print('Import it in the Safe UI (Apps -> Transaction Builder -> Load), simulate with Tenderly, then queue.')


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------
def _fork_account(addr, eth=10):
    addr = web3.to_checksum_address(addr)
    web3.provider.make_request('anvil_impersonateAccount', [addr])
    web3.provider.make_request('anvil_setBalance', [addr, hex(eth * 10**18)])
    return accounts.at(addr, force=True)


def simulate():
    if 'anvil' not in web3.client_version.lower():
        raise SystemExit(f'simulate needs an anvil fork, node is "{web3.client_version}"')
    print(f'\nNetwork: {network.show_active()}  block: {chain.height}\n')
    print_state('Before')
    old_price = tuple(mpo.getPrice(SPA))
    deployer = _fork_account('0x3333333333333333333333333333333333333333')
    oracle, _ = deploy_oracle(deployer)
    acts = preflight(oracle)
    safe = _fork_account(SAFE)
    for a in acts:
        print(f'[Safe] {a}')
        tx = getattr(a.target, a.fn)(*a.args, {'from': safe})
        print(f'    ok  gas={tx.gas_used}\n')
    print_state('After')
    ok = report(oracle_checks(oracle, SAFE) + wiring_checks(oracle, old_price) + stale_checks(oracle))
    _write(acts)
    # brownie persists deployments under chain id 42161, shared with real mainnet; drop the fork-only record
    SPAOracle.remove(oracle)
    print('SIMULATION PASSED' if ok else 'SIMULATION FAILED')


def deploy():
    deployer = get_user('Select deployer ')
    print_state('Before')
    oracle, tx = deploy_oracle(deployer)
    save_deployment_artifacts(
        {'oracle': oracle.address, 'dia_oracle': DIA_ORACLE, 'dia_key': DIA_KEY,
         'dia_max_time_threshold': MAX_TIME_THRESHOLD, 'owner': SAFE,
         'transactions': [get_tx_info('Deployment_transaction', oracle.tx),
                          get_tx_info('Transfer_ownership', tx)]},
        'spaOracle_dia', 'Deployment',
    )
    print(f'Add to deployed/{network.show_active()}/deployment_data.json:  "{DEPLOYMENT_KEY}": "{oracle.address}"\n')
    acts = preflight(oracle)
    _write(acts)


def build_safe_batch():
    print_state('Current')
    oracle = load_oracle()
    if not report(oracle_checks(oracle, SAFE)):
        raise SystemExit('oracle failed checks, not building batch')
    acts = preflight(oracle)
    _write(acts)


def validate():
    print_state('Current')
    oracle = load_oracle()
    checks = oracle_checks(oracle, SAFE)
    if mpo.tokenPriceFeed(SPA)[0] == oracle.address:
        checks += wiring_checks(oracle)
    else:
        print('MasterPriceOracle SPA feed not yet pointed at this oracle: skipping wiring checks\n')
    if not report(checks):
        raise SystemExit('VALIDATION FAILED')
    print('VALIDATION PASSED')


def main():
    print_state('Current')
