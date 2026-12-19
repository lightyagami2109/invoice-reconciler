-- Who still owes money, and how late it is: the chasing list, most overdue first.
SELECT customer,
       COUNT(*) AS open_invoices,
       ROUND(SUM(balance), 2) AS outstanding,
       ROUND(SUM(CASE WHEN days_overdue = 0 THEN balance ELSE 0 END), 2) AS not_due,
       ROUND(SUM(CASE WHEN days_overdue BETWEEN 1 AND 30 THEN balance ELSE 0 END), 2) AS overdue_1_30,
       ROUND(SUM(CASE WHEN days_overdue BETWEEN 31 AND 60 THEN balance ELSE 0 END), 2) AS overdue_31_60,
       ROUND(SUM(CASE WHEN days_overdue > 60 THEN balance ELSE 0 END), 2) AS overdue_60_plus,
       MAX(days_overdue) AS most_days_overdue
FROM invoices
WHERE status <> 'Paid'
GROUP BY customer
ORDER BY most_days_overdue DESC, outstanding DESC;
