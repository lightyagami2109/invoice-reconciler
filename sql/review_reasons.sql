-- Why payments still need a person: the biggest bucket is the next thing worth automating.
-- Payments that matched nothing are counted together at the bottom.
SELECT reason, payments, amount
FROM (
    SELECT m.rule AS reason,
           COUNT(*) AS payments,
           ROUND(SUM(p.amount), 2) AS amount,
           0 AS unmatched_last
    FROM matches AS m
    JOIN payments AS p ON p.payment_id = m.payment_id
    WHERE m.confidence <> 'High'
    GROUP BY m.rule

    UNION ALL

    SELECT 'Not matched to any invoice',
           COUNT(*),
           ROUND(COALESCE(SUM(p.amount), 0), 2),
           1
    FROM payments AS p
    LEFT JOIN matches AS m ON m.payment_id = p.payment_id
    WHERE m.payment_id IS NULL
)
WHERE payments > 0
ORDER BY unmatched_last, payments DESC, amount DESC;
