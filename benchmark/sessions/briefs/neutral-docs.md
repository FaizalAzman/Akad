# Brief: rewrite the EXAMPLES in two documentation files into a neutral domain

## Why
An experiment will ask people to write loan-reporting rules in the Akad library. Its documentation
teaches the syntax with examples that are the very rules of the experiment. You will change the
examples to another domain, so that the documentation still teaches the whole syntax but gives
away no answer.

## Files (edit these two in place, nothing else)
- C:\AI\MSC\bench\sessions\_docs\akad\rule-types.md   (about 50 KB)
- C:\AI\MSC\bench\sessions\_docs\akad\contract-reference.md   (about 39 KB, few places)

Do not open or change any other file in C:\AI\MSC. Do not search the web.

## The neutral domain
An online shop with warehouses. Use these names only:
- `snapshot` stays the alias of the primary dataset (it is a reserved word of the library). It now holds
  one row per product per month: product_id, period, warehouse, category, stock_qty, unit_cost,
  on_sale (bool), discontinued (bool), price_band (1, 2, 3), manual_price_flag (bool), stock_value,
  days_on_shelf, status.
- `orders` (order_id, product_id, order_date, shipped_date, qty, qty_shipped, amount)
- `suppliers` (supplier_id, product_id, contract_start, contract_end)
- `price_changes` (change_id, product_id, change_date, reason)
- `totals` (period, account, amount) with accounts such as 'STOCK_VALUE', 'SALES', 'RETURNS'
- `flows` (period, warehouse, line, amount)
Rule names become shop names such as SHOP-01, SHOP-02, ...

## What to change
1. Every YAML / Python / shell example, table cell and worked example that uses finance terms
   (facility, dpd, days past due, impaired, stage, ECL, allowance, moratorium, restructuring, R&R,
   CCRIS, ledger accounts such as GROSS_FINANCING, floor, financing book, loan, instalment, BNM,
   MFRS, RI-xx) becomes an example of the shop domain.
2. Keep each example's SYNTAX the same: same section, same kind, same keys, same functions, same
   number of measures or lookups, so every feature is still shown. Only names, values and the
   business meaning change.
3. IMPORTANT: do not translate a rule one to one into the same logic with new names if the result
   still shows a complicated finance rule in disguise. Choose a natural, simple shop rule that uses the
   same construct. For example a `lookup` example can be "the days on shelf equal the days since the
   oldest order that is not shipped"; a `requires_run` example can be "a discontinued product may
   return to sale only after 2 months with stock". Use different numbers from the original (not 6, 12,
   30, 90, 1%).
4. Update the worked example under each rule so that its numbers match the new example. Compute them.
5. Links to `contracts/example_financing_book.yaml`: remove the sentence or the link.
6. Keep every sentence that explains behaviour, options, defaults, limits, NULL handling, keys,
   periods, tables of functions and fields. Do not shorten, summarise or reorder them. Only swap
   finance words inside them for shop words.

## How to work
Use the Edit tool, section by section, from the top of each file. Do not use sed or heredocs.

## Check before you finish
Run in Bash:
  grep -niE "facilit|dpd|past due|impair|\bECL|ecl[_0-9]|moratori|restructur|ccris|ledger|financ|\bloan|instal|\bBNM|MFRS|RI-[0-9]|\bstage|write_off|allowance|obligor|debtor|collateral|credit" <file>
Every hit must be either gone or a generic use that gives nothing away (list those you keep).
Then parse every fenced ```yaml block with python yaml.safe_load (use
C:\AI\MSC\bench\.venv312\Scripts\python.exe) and fix any that does not parse and did parse before.

## Return
A short list: number of examples changed per file, grep hits you kept and why, YAML blocks that fail to
parse (if any). Nothing else.
