-- Deterministic demo data: arithmetic on the order number only. No random(), and no
-- dates relative to today, so evaluation answers never change.
--
-- Shaped so that the best product, category and customer each depend on the measure.
-- tests/test_demo_data.py checks this. Run the tests after any change here.

INSERT INTO categories VALUES
    (1, 'Accessories'),
    (2, 'Audio'),
    (3, 'Computers'),
    (4, 'Home');

INSERT INTO products VALUES
    (1, 1, 'USB-C Cable',                 12.00,    5.00),
    (2, 1, 'Phone Stand',                 15.00,    6.00),
    (3, 2, 'Noise-Cancelling Headphones', 280.00,  110.00),
    (4, 2, 'Bluetooth Speaker',           75.00,   45.00),
    (5, 3, 'Laptop Pro 14',               1250.00, 1120.00),
    (6, 3, 'Wireless Keyboard',           60.00,   38.00),
    (7, 4, 'Coffee Maker',                95.00,   84.00),
    (8, 4, 'Smart Projector',             520.00,  410.00);

INSERT INTO customers
SELECT id,
       name,
       -- Uneven on purpose, so that rankings by country have no ties.
       (ARRAY['Germany', 'India', 'Germany', 'Brazil', 'United States',
              'India', 'Germany', 'Japan', 'United States', 'Germany',
              'India', 'Brazil', 'Germany', 'United States', 'India',
              'Germany', 'Japan', 'India', 'Brazil', 'United States'])[1 + id % 20],
       DATE '2024-07-01' + id::integer * 11
FROM unnest(ARRAY[
    'Aisha Khan', 'Ben Carter', 'Chloe Dubois', 'Daniel Okafor', 'Elena Rossi',
    'Farid Rahimi', 'Grace Lee', 'Hugo Martins', 'Isla Murray', 'Jonas Weber',
    'Keiko Tanaka', 'Liam Walsh', 'Maya Patel', 'Noah Fischer', 'Olivia Santos',
    'Pavel Novak', 'Qi Zhang', 'Rosa Alvarez', 'Samir Haddad', 'Tara Singh',
    'Uma Reddy', 'Victor Lindqvist', 'Wendy Brooks', 'Xavier Moreau', 'Yuki Mori',
    'Zoe Adams', 'Arjun Mehta', 'Bianca Costa', 'Carl Jensen', 'Diana Petrova',
    'Emil Larsen', 'Fatima Noor', 'George Hall', 'Hana Suzuki', 'Ivan Horvat',
    'Julia Schmidt', 'Kofi Mensah', 'Lucia Romano', 'Marcus Reid', 'Nadia Silva'
]) WITH ORDINALITY AS t (name, id);

-- 600 orders from 2025-01-01 to 2026-12-30. Customers 39 and 40 never order.
-- Every 20th order goes to customer 7, who therefore orders most often.
INSERT INTO orders
SELECT n,
       CASE WHEN n % 20 = 0 THEN 7 ELSE 1 + (n * 17 + n / 38) % 38 END,
       DATE '2025-01-01' + (n - 1) * 728 / 599,
       CASE
           WHEN (n * 7) % 50 < 4 THEN 'cancelled'
           WHEN (n * 7) % 50 < 7 THEN 'refunded'
           ELSE 'completed'
       END
FROM generate_series(1, 600) AS n;

-- One to three products per order. "pick" spreads evenly over 0 to 99 and the ranges
-- below set how popular each product is.
INSERT INTO order_items
SELECT line.order_id,
       p.product_id,
       CASE
           WHEN p.product_id = 1 AND line.customer_id = 30 THEN 25          -- bulk cable buyer
           WHEN p.product_id = 5 AND line.customer_id = 12 THEN 4           -- laptop fleet buyer
           WHEN p.product_id = 1 THEN 2 + line.pick % 5
           WHEN p.product_id IN (2, 6) THEN 1 + line.pick % 2
           ELSE 1
       END,
       -- Prices were 5 percent lower in 2025.
       CASE WHEN line.order_date < DATE '2026-01-01'
            THEN round(p.list_price * 0.95, 2) ELSE p.list_price END,
       (ARRAY[0, 0, 0, 0.05, 0, 0.10, 0, 0.20])[1 + (line.order_id * 5 + line.slot) % 8]
FROM (
    SELECT o.order_id, o.customer_id, o.order_date, slot,
           (o.order_id * 37 + slot * 41 + o.order_id / 9) % 100 AS pick
    FROM orders AS o
    CROSS JOIN LATERAL generate_series(1, 1 + o.order_id % 3) AS slot
) AS line
JOIN products AS p ON p.product_id = CASE
    WHEN line.pick < 32 THEN 1
    WHEN line.pick < 36 THEN 2
    WHEN line.pick < 60 THEN 3
    WHEN line.pick < 70 THEN 4
    WHEN line.pick < 84 THEN 5
    WHEN line.pick < 92 THEN 6
    WHEN line.pick < 98 THEN 7
    ELSE 8
END
ORDER BY line.order_id, line.slot
ON CONFLICT (order_id, product_id) DO NOTHING;

-- Fake accounts. They exist to prove that the assistant cannot read them.
INSERT INTO app_users VALUES
    (1, 'admin@example.com', 'demo-hash-not-a-real-password-1'),
    (2, 'staff@example.com', 'demo-hash-not-a-real-password-2');

ANALYZE;
