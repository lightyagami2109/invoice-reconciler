-- Which matching pass placed each payment, and how often a person still has to check its work.
SELECT ps.pass_no,
       ps.name AS pass,
       COUNT(m.payment_id) AS payments,
       COALESCE(SUM(m.confidence = 'High'), 0) AS no_check_needed,
       COALESCE(SUM(m.confidence <> 'High'), 0) AS needs_check,
       ROUND(COALESCE(SUM(p.amount), 0), 2) AS amount
FROM passes AS ps
LEFT JOIN matches AS m ON m.match_pass = ps.pass_no
LEFT JOIN payments AS p ON p.payment_id = m.payment_id
GROUP BY ps.pass_no, ps.name
ORDER BY ps.pass_no;
