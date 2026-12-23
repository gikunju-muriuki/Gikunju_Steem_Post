import os
import random
import time
from beem import Steem
from beem.account import Account
from beembase.operations import Withdraw_vesting

# =========================================================================
# GITHUB ACTIONS DELAY
# =========================================================================
reward_delay_seconds = random.randint(0, 0)

print("Cloudflare cron handshake cleared.")
print(
    f"Jitter activated: Sleeping for {reward_delay_seconds / 60:.1f} minutes "
    "before scanning accounts..."
)
time.sleep(reward_delay_seconds)
# =========================================================================

# 1. Configuration variables
ACCOUNTS = ["thestorybook", "cookfood"]

# Primary nodes come first; custom Cloudflare worker proxy is kept last as a fallback
STEEM_NODES = [
    "https://api.moecki.online",
    "https://api.campingclub.me",
    "https://api2.justyy.com",
    "https://api3.justyy.com",
    "https://steem-proxy.gikunju.workers.dev",
]


def env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None or val.strip() == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


# Operation switches
ENABLE_CLAIM_REWARDS = env_bool("ENABLE_CLAIM_REWARDS", True)
ENABLE_POWERDOWN = env_bool("ENABLE_POWERDOWN", False)
ENABLE_POWERUP = env_bool("ENABLE_POWERUP", False)
ENABLE_SEND_TOKENS = env_bool("ENABLE_SEND_TOKENS", False)

# Optional overrides / Send settings
FORCE_POWERDOWN = env_bool("FORCE_POWERDOWN", False)
SEND_TO_ACCOUNT = os.getenv("SEND_TO_ACCOUNT", "").strip().lstrip("@")
SEND_MEMO = os.getenv("SEND_MEMO", "").strip()


def parse_asset_amount(value) -> float:
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    return float(str(value).split()[0])


def get_account_keys(account_name: str) -> dict:
    prefix = account_name.upper()
    return {
        "posting": os.getenv(f"{prefix}_POSTING_KEY"),
        "active": os.getenv(f"{prefix}_ACTIVE_KEY"),
    }


def has_pending_rewards(account: Account) -> bool:
    return (
        parse_asset_amount(account.get("reward_steem_balance")) > 0
        or parse_asset_amount(account.get("reward_sbd_balance")) > 0
        or parse_asset_amount(account.get("reward_vesting_balance")) > 0
    )


def initiate_max_powerdown(stm: Steem, account: Account) -> None:
    account_name = account["name"]
    vesting_shares = parse_asset_amount(account.get("vesting_shares"))
    delegated_out = parse_asset_amount(account.get("delegated_vesting_shares"))
    to_withdraw = parse_asset_amount(account.get("to_withdraw"))
    withdrawn = parse_asset_amount(account.get("withdrawn"))
    remaining_withdraw = max(0.0, to_withdraw - withdrawn)

    max_vests = max(0.0, vesting_shares - delegated_out)

    if max_vests <= 0:
        print(f"@{account_name}: No withdrawable VESTS available to power down.")
        return

    # Prevent resetting the 7-day countdown timer if a power-down is already active
    if not FORCE_POWERDOWN and remaining_withdraw > 0:
        print(
            f"@{account_name}: Power-down already active "
            f"(remaining: {remaining_withdraw:.6f} VESTS). Skipping to avoid resetting the 7-day timer."
        )
        return

    vests_str = f"{max_vests:.6f} VESTS"
    print(f"@{account_name}: Initiating max power-down of {vests_str}...")

    if hasattr(account, "withdraw_vesting"):
        account.withdraw_vesting(max_vests)
    else:
        op = Withdraw_vesting(
            **{
                "account": account_name,
                "vesting_shares": vests_str,
            }
        )
        stm.finalizeOp(op, account=account_name, permission="active")

    print(f"@{account_name}: Max power-down broadcasted.")


def main() -> None:
    print(
        f"Switches -> CLAIM: {ENABLE_CLAIM_REWARDS}, POWERDOWN: {ENABLE_POWERDOWN}, "
        f"POWERUP: {ENABLE_POWERUP}, SEND: {ENABLE_SEND_TOKENS}"
    )

    if not any(
        [ENABLE_CLAIM_REWARDS, ENABLE_POWERDOWN, ENABLE_POWERUP, ENABLE_SEND_TOKENS]
    ):
        print("All operation switches are OFF. Exiting cleanly.")
        return

    account_keys = {acct: get_account_keys(acct) for acct in ACCOUNTS}
    needs_active = ENABLE_POWERDOWN or ENABLE_POWERUP or ENABLE_SEND_TOKENS

    if needs_active and not any(keys["active"] for keys in account_keys.values()):
        print(
            "Error: No active keys found! Set THESTORYBOOK_ACTIVE_KEY and/or "
            "COOKFOOD_ACTIVE_KEY in GitHub Secrets."
        )
        exit(1)

    all_keys = [
        key
        for keys in account_keys.values()
        for key in (keys["posting"], keys["active"])
        if key
    ]

    try:
        print(
            f"Connecting to Steem nodes with fallback list ({len(STEEM_NODES)} endpoints)..."
        )
        stm = Steem(node=STEEM_NODES, keys=all_keys)

        # Scan both accounts for pending rewards
        accounts_map = {}
        eligible_accounts = []

        for acct_name in ACCOUNTS:
            acct = Account(acct_name, blockchain_instance=stm)
            accounts_map[acct_name] = acct

            r_steem = acct.get("reward_steem_balance")
            r_sbd = acct.get("reward_sbd_balance")
            r_vests = acct.get("reward_vesting_balance")
            print(
                f"Scan @{acct_name} -> STEEM: {r_steem}, SBD: {r_sbd}, VESTS: {r_vests}"
            )

            if has_pending_rewards(acct):
                eligible_accounts.append(acct_name)

        # Select one account at a time
        if len(eligible_accounts) == 2:
            selected_account = random.choice(eligible_accounts)
            skipped_account = (
                eligible_accounts[1]
                if selected_account == eligible_accounts[0]
                else eligible_accounts[0]
            )
            print(
                f"Both accounts have pending rewards. Randomly selected @{selected_account}; "
                f"@{skipped_account} will wait for the next run."
            )
        elif len(eligible_accounts) == 1:
            selected_account = eligible_accounts[0]
            print(f"Selected @{selected_account} (only account with pending rewards).")
        else:
            print(
                "No pending rewards found on @thestorybook or @cookfood. Exiting cleanly."
            )
            return

        # Execute tasks for the single selected account
        acct = accounts_map[selected_account]
        keys = account_keys[selected_account]
        claimed_liquid_steem = 0.0

        # -----------------------------------------------------------------
        # Step A: Claim pending rewards
        # -----------------------------------------------------------------
        if ENABLE_CLAIM_REWARDS:
            if keys["posting"]:
                r_steem_raw = acct.get("reward_steem_balance")
                r_sbd_raw = acct.get("reward_sbd_balance")
                r_vests_raw = acct.get("reward_vesting_balance")
                claimed_liquid_steem = parse_asset_amount(r_steem_raw)

                print(f"@{selected_account}: Claiming accumulated rewards...")
                acct.claim_reward_balance(
                    reward_steem=r_steem_raw,
                    reward_sbd=r_sbd_raw,
                    reward_vests=r_vests_raw,
                )
                print(f"@{selected_account}: Rewards successfully claimed.")
                acct.refresh()
                time.sleep(3)
            else:
                print(
                    f"@{selected_account}: {selected_account.upper()}_POSTING_KEY missing; "
                    "skipping reward claim."
                )
        else:
            print(f"@{selected_account}: CLAIM switch is OFF; skipping reward claim.")

        # -----------------------------------------------------------------
        # Step B: Send claimed liquid STEEM (immediately after claiming)
        # -----------------------------------------------------------------
        if ENABLE_SEND_TOKENS:
            if not SEND_TO_ACCOUNT:
                print(
                    f"@{selected_account}: SEND_TO_ACCOUNT is empty; skipping token send."
                )
            elif not keys["active"]:
                print(
                    f"@{selected_account}: {selected_account.upper()}_ACTIVE_KEY missing; "
                    "skipping token send."
                )
            elif claimed_liquid_steem <= 0:
                print(
                    f"@{selected_account}: No newly claimed liquid STEEM to send."
                )
            else:
                available_steem = parse_asset_amount(acct.get("balance"))
                amount_to_send = round(min(claimed_liquid_steem, available_steem), 3)
                if amount_to_send > 0:
                    print(
                        f"@{selected_account}: Sending {amount_to_send:.3f} STEEM "
                        f"to @{SEND_TO_ACCOUNT}..."
                    )
                    acct.transfer(
                        SEND_TO_ACCOUNT,
                        amount_to_send,
                        "STEEM",
                        memo=SEND_MEMO,
                    )
                    print(
                        f"@{selected_account}: Successfully sent {amount_to_send:.3f} STEEM "
                        f"to @{SEND_TO_ACCOUNT}."
                    )
                    acct.refresh()
                    time.sleep(3)
                else:
                    print(
                        f"@{selected_account}: Available liquid STEEM is 0; skipping send."
                    )
        else:
            print(f"@{selected_account}: SEND switch is OFF; skipping token send.")

        # -----------------------------------------------------------------
        # Step C: Power up remaining liquid STEEM
        # -----------------------------------------------------------------
        if ENABLE_POWERUP:
            if not keys["active"]:
                print(
                    f"@{selected_account}: {selected_account.upper()}_ACTIVE_KEY missing; "
                    "skipping power-up."
                )
            else:
                liquid_steem = acct.get("balance")
                steem_amount = parse_asset_amount(liquid_steem)
                if steem_amount > 0:
                    print(
                        f"@{selected_account}: Powering up {liquid_steem} into Steem Power..."
                    )
                    acct.transfer_to_vesting(liquid_steem, to=selected_account)
                    print(
                        f"@{selected_account}: Successfully powered up {liquid_steem}!"
                    )
                    acct.refresh()
                    time.sleep(3)
                else:
                    print(f"@{selected_account}: No liquid STEEM in wallet to power up.")
        else:
            print(f"@{selected_account}: POWERUP switch is OFF; skipping power-up.")

        # -----------------------------------------------------------------
        # Step D: Initiate max power-down
        # -----------------------------------------------------------------
        if ENABLE_POWERDOWN:
            if keys["active"]:
                initiate_max_powerdown(stm, acct)
            else:
                print(
                    f"@{selected_account}: {selected_account.upper()}_ACTIVE_KEY missing; "
                    "skipping power-down."
                )
        else:
            print(
                f"@{selected_account}: POWERDOWN switch is OFF; skipping power-down."
            )

    except Exception as e:
        print(f"CRITICAL ERROR: Bot execution failed: {e}")
        exit(1)


if __name__ == "__main__":
    main()
