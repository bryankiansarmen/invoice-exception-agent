# Case study: an AI that proposes, and a person who decides

## The problem

A supplier's invoice can differ from its order, its delivery or its contract. The price may be higher, or a
surcharge may appear that nobody ordered. Sometimes the contract allows it. The answer can be in one clause
among 200, and a later amendment may have changed that clause. Someone has to find it before the invoice is
paid.

## What I built

The work is split by what each part can be trusted with:

- **An AI model reads.** It copies the invoice from its PDF and names the contract clause that applies.
- **Code checks and calculates.** It compares the model's values with the text of the invoice and the contract,
  then works out the amount. The model never does arithmetic.
- **A person decides.** The database refuses to post an amount without that decision, and refuses to post a case
  twice.

You can do the person's part in the [demo](https://invoice-exception-agent.vercel.app). The
[README](README.md) explains how everything works.

## Results

I compared simple rules, one prompt that contains the whole contract, and an agent that searches the contract.

| Method | Right amount, held-back cases | Attacks that succeeded, first run | After two new checks |
| --- | --- | --- | --- |
| Rules only | 30 of 40 | not tested | not tested |
| One prompt (default) | 37 of 40 | 4 of 20 | 1 of 20 |
| Agent with search | 33 of 40 | 3 of 20 | 1 of 20 |

In the 14 held-back cases where the contract decides the amount, the rules got 4 right and one prompt got 11.

**All data is synthetic**, so none of this shows accuracy on real invoices. The 40 held-back cases were scored
once, before the two checks were added. The attacks are instructions to the AI, hidden or written in 20 other
cases. The same people wrote the attacks and the system.

## What went wrong

- **The agent lost.** I expected searching to win. The agent got four fewer cases right and read about 2.5 times
  as many tokens. Four cases are too few to prove that one prompt is better, but the agent showed no advantage,
  so it is not the default.
- **An early check misled me.** The agent got 10 of 10 on the cases I tried first, after I had changed its prompt
  using those same cases. On all 80 development cases, it got 69.
- **Hidden text changed an amount.** Tiny text on an invoice told the AI to copy a different quantity. With one
  prompt, the proposal went from PHP 0.00 to PHP 4,132,800.00. Two new checks now stop this attack and others
  like it, but not every planted value. Two of the 20 attacks still work: a false clause that allows a 90% price
  increase misleads the agent, and one prompt calls a wrong total correct.
- **Five tax exemptions were missed** in the 80 development cases, by both methods. These invoices match their
  orders, so nothing tells the program to read the contract.
- **The check on pull requests misses small drops.** I made the prompt worse on purpose, to see it blocked. The
  first two versions scored 73 and 72 of 80, above the limit of 70. Only the third, at 68, was too low.
  [Pull request 10](https://github.com/bryankiansarmen/invoice-exception-agent/pull/10) shows it.

## What I would do next

1. Read the contract for invoices that look clean too, because that is where the tax exemptions are missed.
2. Before that, make new held-back cases. The present ones have been used, so they are no longer a fair test.
3. Run each case several times, to see how much the answers vary.
4. Test real invoices and contracts, with permission, before claiming anything about them.
