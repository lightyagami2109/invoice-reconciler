-- The reconciliation funnel: how many incoming payments make it through each step
-- without a person having to touch them.
WITH steps AS (
    SELECT 1 AS step, 'Payments received' AS stage,
           COUNT(*) AS payments, COALESCE(SUM(amount), 0) AS amount
    FROM payments

    UNION ALL

    SELECT 2, 'Matched to an invoice',
           COUNT(*), COALESCE(SUM(p.amount), 0)
    FROM matches AS m
    JOIN payments AS p ON p.payment_id = m.payment_id

    UNION ALL

    SELECT 3, 'Matched with no check needed',
           COUNT(*), COALESCE(SUM(p.amount), 0)
    FROM matches AS m
    JOIN payments AS p ON p.payment_id = m.payment_id
    WHERE m.confidence = 'High'
)
SELECT step,
       stage,
       payments,
       ROUND(amount, 2) AS amount,
       ROUND(100.0 * payments / NULLIF(FIRST_VALUE(payments) OVER (ORDER BY step), 0), 1) AS pct_of_received,
       ROUND(100.0 * payments / NULLIF(LAG(payments) OVER (ORDER BY step), 0), 1) AS pct_of_previous_step
FROM steps
ORDER BY step;
