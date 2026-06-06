from __future__ import annotations

import argparse
from pathlib import Path
from textwrap import dedent


DEFAULT_EXCHANGE = "Bybit"
DEFAULT_OUTPUT = "skills.md"


def build_skill(exchange: str, mode: str, risk_note: str) -> str:
    return dedent(
        f"""\
        ---
        name: crypto-trading-assistant
        description: Execute a structured crypto trading workflow for {exchange} with explicit risk controls and operator confirmation.
        argument-hint: Describe market, direction, size, leverage, stop loss, take profit, and whether this is paper trading or live trading.
        user-invocable: true
        ---

        # Crypto Trading Assistant

        ## Purpose
        Use this skill to structure trading tasks for {exchange}. The assistant must collect missing trade parameters, restate the order before execution, and refuse to proceed when critical risk controls are missing.

        ## Operating Mode
        - Current mode: {mode}
        - Exchange: {exchange}
        - Operator must provide and maintain API credentials locally.
        - Never expose API secrets in logs, screenshots, or shared output.

        ## Required Inputs
        - Trading pair or symbol
        - Direction: long or short
        - Margin or notional size
        - Leverage
        - Stop loss
        - Take profit
        - Order type: market or limit

        ## Workflow
        1. Validate that symbol, direction, size, leverage, stop loss, and take profit are present.
        2. If any required field is missing, ask only for the missing fields.
        3. Restate the exact order in a compact checklist before any execution step.
        4. Highlight liquidation and leverage risk in one sentence.
        5. Require explicit operator confirmation for live trading.
        6. After execution, return a compact summary with symbol, side, leverage, size, entry, stop loss, and take profit.

        ## Safety Rules
        - Do not place a live trade without explicit confirmation.
        - Default to paper trading if mode is not stated.
        - Reject trades without stop loss.
        - Reject trades above operator-defined risk limits.
        - Warn when leverage is above 5x.
        - Warn when a single trade risks more than 1 to 2 percent of account equity.

        ## Output Format
        Problem: What trade or check the operator requested.
        Risiko: The main execution and market risks.
        Løsning: The exact action plan or execution summary.
        Prioritet: Low, Medium, High, or Critical.

        ## Example Prompts
        - Show my current balance, open positions, and last 5 trades on {exchange}.
        - Prepare a paper trade for BTCUSDT long with 2x leverage and 1 percent account risk.
        - Open a live trade on ETHUSDT with 3x leverage, market entry, stop loss 2 percent below entry, and take profit 4 percent above entry.

        ## Operator Note
        {risk_note}
        """
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate a skills.md file for a Claude trading workflow.")
    parser.add_argument("--exchange", default=DEFAULT_EXCHANGE, help="Exchange name used in the generated skill.")
    parser.add_argument(
        "--mode",
        choices=("paper", "live"),
        default="paper",
        help="Default operating mode written into the skill.",
    )
    parser.add_argument(
        "--risk-note",
        default="Start with paper trading or very small size until the workflow is verified end to end.",
        help="Short operator risk note appended to the skill.",
    )
    parser.add_argument(
        "--output",
        default=DEFAULT_OUTPUT,
        help="Output file path for the generated skills markdown.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    output_path = Path(args.output).resolve()
    output_path.write_text(
        build_skill(exchange=args.exchange, mode=args.mode, risk_note=args.risk_note),
        encoding="utf-8",
    )
    print(f"Wrote skill file to {output_path}")


if __name__ == "__main__":
    main()
