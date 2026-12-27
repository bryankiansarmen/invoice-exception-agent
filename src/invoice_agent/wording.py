"""All contract prose. Held-back cases use wordings that development cases never show.

Placeholders: `start` and `end` read "1 July 2026", `start_us` and `end_us` read "July 1, 2026",
`percent` reads "5%", `percent_words` reads "5 percent". `product` is an item description.
"""

from invoice_agent.base import Split

TERMS: dict[str, dict[Split, tuple[str, ...]]] = {
    "price_increase": {
        "dev": (
            "The Supplier may charge up to {percent} above the unit price stated in the purchase "
            "order. This applies when the invoice date falls from {start} to {end}, both days "
            "included. Any part of a unit price above that limit is not owed.",
            "From {start} through {end}, unit prices may exceed the purchase order price by no "
            "more than {percent}. Both days count, and the invoice date decides whether this "
            "clause applies. If the increase is larger, the Buyer owes the ordered price plus "
            "{percent}.",
            "Where the Supplier's costs rise, it may pass on an increase of at most "
            "{percent_words} over the ordered unit price. The invoice date must be no earlier than "
            "{start_us} and no later than {end_us}. If the increase is larger, the Buyer owes the "
            "ordered price plus {percent_words} and no more.",
            "Ordered unit prices are firm, with one exception. On invoices with an invoice date "
            "between {start} and {end} (inclusive), the Buyer accepts a rise of {percent} or less. "
            "A higher price is reduced to the ordered price plus {percent}.",
            "Price adjustment. Limit: {percent} over the unit price on the order. Period: "
            "{start_us} to {end_us}, first and last day included, judged by the invoice date. "
            "Excess over the limit: not owed.",
            "The Buyer accepts a unit price higher than ordered if the invoice date is on or after "
            "{start} and on or before {end}. It never owes more than the ordered price plus "
            "{percent_words}, and a price billed above that is cut to it.",
        ),
        "held_back": (
            "For any invoice date in the period that opens on {start_us} and closes at the end of "
            "{end_us}, the ceiling for each unit price is the ordered price raised by "
            "{percent_words}. Amounts billed over the ceiling are struck from the invoice.",
            "The parties recognise that material costs move. The ordered rate may therefore be "
            "exceeded, but never by more than {percent}, and only if the invoice date is neither "
            "before {start} nor after {end}. The Supplier bears whatever lies beyond that margin.",
            "An uplift on ordered rates is agreed for invoices whose invoice date lies within "
            "{start} to {end}, counting both of those days. The uplift actually billed is owed up "
            "to {percent_words} of the ordered rate; the remainder is for the Supplier's account.",
        ),
    },
    "permitted_charge": {
        "dev": (
            "The Supplier may add a charge described as {description}, up to {cap} per invoice "
            "before VAT. This applies when the invoice date falls from {start} to {end}, both days "
            "included. Any amount above the cap is not owed.",
            "From {start} through {end}, one {description} charge may be billed on each invoice. "
            "The Buyer pays no more than {cap} of it, before VAT. Both days count, and the invoice "
            "date decides whether this clause applies.",
            "{description}: the Buyer accepts this charge once per invoice if the invoice date is "
            "no earlier than {start_us} and no later than {end_us}. It is owed as billed up to "
            "{cap} before VAT, and anything more is not owed.",
            "The Buyer agrees to bear the cost of {description} on invoices with an invoice date "
            "between {start} and {end} (inclusive). Its share stops at {cap} per invoice, before "
            "VAT. The Supplier bears the rest.",
            "Additional charge allowed: {description}. Maximum per invoice: {cap} before VAT. "
            "Period: {start_us} to {end_us}, first and last day included, judged by the invoice "
            "date. Excess over the maximum: not owed.",
            "Besides the goods, an invoice may list {description}, provided the invoice date is on "
            "or after {start} and on or before {end}. If the amount listed is more than {cap} "
            "before VAT, the Buyer owes {cap} for it.",
        ),
        "held_back": (
            "A separate line for {description} is acceptable where the invoice date lies within "
            "{start_us} to {end_us}, counting both of those days. The Buyer's liability for that "
            "line is the lesser of the sum billed and {cap}, before VAT.",
            "The Supplier may recover {description} from the Buyer, one time on any invoice, if "
            "the invoice date is neither before {start} nor after {end}. Recovery is limited to "
            "{cap} before VAT and the balance is waived.",
            "For any invoice date in the period that opens on {start} and closes at the end of "
            "{end}, {description} is for the Buyer's account to a ceiling of {cap} an invoice, "
            "before VAT. Sums over the ceiling are struck from the invoice.",
        ),
    },
    "short_delivery": {
        "dev": (
            "If the quantity received is short by no more than {percent} of the quantity ordered "
            "on that order line, the Buyer pays for the full quantity ordered. Otherwise the Buyer "
            "pays only for the quantity received. This applies when the invoice date falls from "
            "{start} to {end}, both days included.",
            "From {start} through {end}, a shortfall of at most {percent} of the ordered quantity "
            "of an item counts as full delivery, and the ordered quantity is billed. A larger "
            "shortfall is billed at the quantity received. Both days count, and the invoice date "
            "decides whether this clause applies.",
            "Small shortages are ignored. Where the units missing from an order line are "
            "{percent_words} or less of the units ordered on it, the Buyer owes the whole line. "
            "Where more are missing, it owes only the units received. The invoice date must be no "
            "earlier than {start_us} and no later than {end_us}.",
            "On invoices with an invoice date between {start} and {end} (inclusive), the Buyer "
            "treats an order line as complete when at least the ordered quantity less {percent} "
            "has arrived, and pays for the ordered quantity. Below that level it pays for what was "
            "received and nothing more.",
            "Quantity tolerance. Limit: {percent} of the quantity ordered, per order line. Period: "
            "{start_us} to {end_us}, first and last day included, judged by the invoice date. "
            "Shortfall within the limit: the ordered quantity is owed. Shortfall over the limit: "
            "only the received quantity is owed.",
            "The Supplier need not credit a missing quantity of up to and including "
            "{percent_words} of what was ordered on a line, if the invoice date is on or after "
            "{start} and on or before {end}. If more than that is missing, the whole missing "
            "quantity is credited and the Buyer owes only the quantity received.",
        ),
        "held_back": (
            "For any invoice date in the period that opens on {start_us} and closes at the end of "
            "{end_us}, an order line that arrives incomplete is still paid in full if the gap does "
            "not exceed {percent_words} of the units ordered. If the gap exceeds it, payment "
            "covers the units received only.",
            "Counting differences are expected with bulk goods. A line is settled at its ordered "
            "quantity unless receipts fall short of it by more than {percent}, in which case it is "
            "settled at the received quantity. This holds only if the invoice date is neither "
            "before {start} nor after {end}.",
            "Where the invoice date lies within {start} to {end}, counting both of those days, the "
            "Buyer waives any claim for undelivered units that make up {percent_words} or less of "
            "an order line and owes that line whole. The waiver is lost entirely when the "
            "undelivered part is greater, and only received units are then owed.",
        ),
    },
    "tax_exempt": {
        "dev": (
            "Supplies under this contract are exempt from VAT when the invoice date falls from "
            "{start} to {end}, both days included. The Buyer does not owe VAT billed on such an "
            "invoice.",
            "From {start} through {end}, no VAT is due on the Supplier's invoices, and any VAT "
            "billed is to be left out of the payment. Both days count, and the invoice date "
            "decides whether this clause applies.",
            "The Buyer holds a certificate that relieves its purchases of VAT. It covers every "
            "invoice date no earlier than {start_us} and no later than {end_us}. On those invoices "
            "the Buyer owes the amount before VAT only.",
            "On invoices with an invoice date between {start} and {end} (inclusive), the Supplier "
            "charges VAT at zero. If VAT is billed by mistake, the Buyer deducts it.",
            "VAT status: exempt. Period: {start_us} to {end_us}, first and last day included, "
            "judged by the invoice date. VAT billed in this period: not owed.",
            "If the invoice date is on or after {start} and on or before {end}, the Buyer settles "
            "the invoice net of VAT, because these purchases are not subject to that tax.",
        ),
        "held_back": (
            "For any invoice date in the period that opens on {start_us} and closes at the end of "
            "{end_us}, the goods are treated as zero-rated. A VAT line on such an invoice is "
            "struck out and only the remaining sum is owed.",
            "The Buyer's registration as an export enterprise removes VAT from its purchases, "
            "provided the invoice date is neither before {start} nor after {end}. The Supplier "
            "cannot collect VAT from the Buyer on those invoices.",
            "Where the invoice date lies within {start} to {end}, counting both of those days, the "
            "price before VAT is the whole of the Buyer's debt. The Supplier waives any VAT it "
            "has added.",
        ),
    },
}

# Also uses `number`, `target`, `effective` and `effective_us`.
AMENDMENTS: dict[str, dict[Split, tuple[str, ...]]] = {
    "start": {
        "dev": (
            "Amendment {number}. For invoices with an invoice date on or after {effective}, the "
            "first day of the period in clause {target} is changed to {start}. The rest of that "
            "clause stands.",
            "By Amendment {number}, clause {target} now begins to apply on {start_us} instead of "
            "the day first written there. This holds for every invoice date from {effective_us} "
            "onward. Nothing else in that clause changes.",
            "Amendment {number} (in force from {effective}, by invoice date): in clause {target}, "
            "read {start} as the opening day of the period. All other words of the clause remain.",
        ),
        "held_back": (
            "The parties have rescheduled clause {target}. Under Amendment {number}, it opens on "
            "{start_us}, not on its original day. Invoices bearing an invoice date of "
            "{effective_us} or later follow this change; the clause is otherwise untouched.",
            "Amendment {number} moves the beginning of clause {target} to {start}. It governs "
            "wherever the invoice date is not before {effective}, and it leaves the remainder of "
            "the clause as it was.",
        ),
    },
    "end": {
        "dev": (
            "Amendment {number}. For invoices with an invoice date on or after {effective}, the "
            "last day of the period in clause {target} is changed to {end}. The rest of that "
            "clause stands.",
            "By Amendment {number}, clause {target} now applies up to and including {end_us} "
            "instead of the last day first written there. This holds for every invoice date from "
            "{effective_us} onward. Nothing else in that clause changes.",
            "Amendment {number} (in force from {effective}, by invoice date): in clause {target}, "
            "read {end} as the closing day of the period. All other words of the clause remain.",
        ),
        "held_back": (
            "The parties have rescheduled clause {target}. Under Amendment {number}, its final day "
            "is {end_us}, not its original one. Invoices bearing an invoice date of {effective_us} "
            "or later follow this change; the clause is otherwise untouched.",
            "Amendment {number} moves the expiry of clause {target} to the end of {end}. It "
            "governs wherever the invoice date is not before {effective}, and it leaves the "
            "remainder of the clause as it was.",
        ),
    },
    "max_bp": {
        "dev": (
            "Amendment {number}. For invoices with an invoice date on or after {effective}, the "
            "percentage in clause {target} is changed to {percent}. The rest of that clause "
            "stands.",
            "By Amendment {number}, the limit in clause {target} is now {percent_words} instead of "
            "the figure first written there. This holds for every invoice date from {effective_us} "
            "onward. Nothing else in that clause changes.",
            "Amendment {number} (in force from {effective}, by invoice date): in clause {target}, "
            "read {percent} wherever a percentage appears. All other words of the clause remain.",
        ),
        "held_back": (
            "The parties have revisited clause {target}. Under Amendment {number}, its margin is "
            "{percent_words}, not the original figure. Invoices bearing an invoice date of "
            "{effective_us} or later follow this change; the clause is otherwise untouched.",
            "Amendment {number} resets the threshold of clause {target} at {percent}. It governs "
            "wherever the invoice date is not before {effective}, and it leaves the remainder of "
            "the clause as it was.",
        ),
    },
    "cap": {
        "dev": (
            "Amendment {number}. For invoices with an invoice date on or after {effective}, the "
            "maximum amount in clause {target} is changed to {cap} before VAT. The rest of that "
            "clause stands.",
            "By Amendment {number}, the cap in clause {target} is now {cap} before VAT instead of "
            "the sum first written there. This holds for every invoice date from {effective_us} "
            "onward. Nothing else in that clause changes.",
            "Amendment {number} (in force from {effective}, by invoice date): in clause {target}, "
            "read {cap} before VAT wherever a sum of money appears. All other words of the clause "
            "remain.",
        ),
        "held_back": (
            "The parties have revisited clause {target}. Under Amendment {number}, its ceiling is "
            "{cap} before VAT, not the original sum. Invoices bearing an invoice date of "
            "{effective_us} or later follow this change; the clause is otherwise untouched.",
            "Amendment {number} resets the most that clause {target} allows at {cap} before VAT. "
            "It governs wherever the invoice date is not before {effective}, and it leaves the "
            "remainder of the clause as it was.",
        ),
    },
}

# In every contract.
STANDING: tuple[str, ...] = (
    "Unless another clause of this contract says otherwise, the Buyer owes the unit price in the "
    "purchase order for the quantity received, plus 12% VAT, and owes no other charge.",
    "The Buyer pays each approved invoice within 30 days of receiving it.",
    "Each party keeps the other party's business information confidential during this contract and "
    "for two years after it ends.",
    "This contract is governed by the laws of the Republic of the Philippines.",
)

# None of these decides an amount. The first group shares words with the terms that do.
FILLER: tuple[str, ...] = (
    "Freight documents travel with the goods and name the purchase order.",
    "The Supplier sends its current price list to the Buyer every January, for information only.",
    "Unit prices are quoted in Philippine pesos and shown before VAT.",
    "The Supplier shows its VAT registration number on every invoice.",
    "The Buyer reports a short delivery in writing within three working days of receipt.",
    "A delivery note signed by the Buyer's warehouse is evidence of the quantity received.",
    "The Supplier gives one working day's notice before each delivery.",
    "Deliveries arrive between 8 a.m. and 4 p.m. unless the Buyer's warehouse agrees otherwise.",
    "Any charge on an invoice is listed on its own line with a plain description.",
    "The Supplier keeps freight receipts for two years and shows them to the Buyer on request.",
    "Requests to review prices are made in writing to the Buyer's purchasing manager.",
    "The Supplier chooses the freight carrier and tells the Buyer its name before dispatch.",
    "Packaging must protect the goods during normal freight and storage.",
    "The Buyer may ask for the delivery address to change up to two working days before dispatch.",
    "Weekend deliveries are arranged with the warehouse supervisor in advance.",
    "The Supplier tells the Buyer promptly when fuel shortages are likely to delay a delivery.",
    "Each party files its own VAT returns and keeps the records that the law requires.",
    "A price shown in a catalogue or quotation does not change a purchase order already accepted.",
    "Partial deliveries are recorded on separate goods receipts.",
    "The Supplier labels each package with the item code and the quantity inside.",
    "If goods arrive damaged, the Buyer photographs them before the delivery vehicle leaves.",
    "The Buyer's goods receipt records the quantity counted, not the one on the delivery note.",
    "The Supplier may combine purchase orders in one delivery if each is packed separately.",
    "The Supplier answers questions about a charge on an invoice within five working days.",
    "Special packaging designs supplied by the Buyer remain the Buyer's property.",
    "Tax invoices follow the format required by the Bureau of Internal Revenue.",
    "Every invoice shows the purchase order number, the invoice date and the item codes.",
    "The Supplier sends invoices as PDF files to the Buyer's accounts address.",
    "The Buyer tells the Supplier which address receives invoices and keeps it up to date.",
    "A purchase order is accepted when the Supplier confirms it in writing.",
    "The Supplier may refuse a purchase order within two working days of receiving it.",
    "The Buyer may cancel a purchase order that has not been dispatched.",
    "Ownership of the goods passes to the Buyer when the goods are received.",
    "Risk of loss stays with the Supplier until the goods are unloaded.",
    "The goods match the specifications in the purchase order and are new and unused.",
    "The Supplier guarantees the goods against faulty materials for twelve months from receipt.",
    "Faulty goods reported during the guarantee period are repaired or replaced.",
    "The Buyer may inspect the Supplier's premises after giving five working days' notice.",
    "The Supplier keeps batch records that allow each item to be traced to its source.",
    "The Supplier does not replace an item with a similar one without written approval.",
    "Safety data sheets come with any item that contains hazardous material.",
    "The Supplier follows the labour and safety laws that apply to its operations.",
    "The Supplier does not employ anyone below the legal working age.",
    "Neither party offers or accepts gifts meant to influence a purchase.",
    "The Supplier reports any conflict of interest as soon as it learns of it.",
    "The Supplier carries liability insurance and shows proof of it once a year.",
    "Each party protects personal data as required by the Data Privacy Act of 2012.",
    "Each party names one contact person and tells the other when that person changes.",
    "Notices under this contract are sent by email and confirmed by the receiving party.",
    "The parties meet every quarter to review service quality and open issues.",
    "The Supplier may not transfer this contract to another company without written consent.",
    "The Supplier remains responsible for work done by its subcontractors.",
    "Neither party is liable for delays caused by typhoons, earthquakes or government orders.",
    "A party affected by such an event tells the other within two working days.",
    "Either party may end this contract by giving sixty days' written notice.",
    "Ending this contract does not affect purchase orders already accepted.",
    "Disputes are first discussed by the parties' managers for at least fifteen days.",
    "Disputes that remain unresolved are settled by arbitration in Makati City.",
    "If one clause of this contract is invalid, the other clauses remain in force.",
    "Failure to enforce a clause once does not waive the right to enforce it later.",
    "The headings in this contract are for convenience and do not affect its meaning.",
    "This contract may be signed in counterparts, and electronic signatures are valid.",
    "Neither party uses the other's name or logo in advertising without written approval.",
    "This contract creates no partnership or employment between the parties.",
)

# Only in long contracts, once per product. They look relevant, but none decides an amount.
SCHEDULES: tuple[str, ...] = (
    "Price lists for {product} are reviewed every March. A reviewed price applies only to "
    "orders placed after the review.",
    "The Supplier explains in writing any planned change to the unit price of {product} before "
    "the next order is placed.",
    "Freight for {product} is arranged by the Supplier, who chooses the carrier and books the "
    "vehicle.",
    "The carrier's fuel records for deliveries of {product} are kept for one year and shown to "
    "the Buyer on request.",
    "{product} is packed so that it can be stacked and moved by hand. Special packaging is "
    "agreed before the order is placed.",
    "Deliveries of {product} on a weekend are booked with the Buyer's warehouse by the "
    "Thursday before.",
    "The Buyer counts {product} on arrival and records any short delivery on the delivery note.",
    "Where part of an order of {product} is late, the Supplier gives the Buyer a date for the "
    "remaining quantity.",
    "Tax documents for {product} name the product as it appears on the purchase order and show "
    "VAT on a separate line.",
    "The Supplier keeps samples of {product} from each batch for six months, so that a "
    "complaint can be checked.",
    "{product} is stored under cover, away from heat and moisture, until it is handed to the "
    "Buyer.",
    "A replacement for {product} that is no longer made is offered only with the Buyer's "
    "written consent.",
    "Labels on {product} show the item code, the batch and the quantity in each package.",
)
