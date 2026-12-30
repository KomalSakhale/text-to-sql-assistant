-- Demo e-commerce shop. The app reads the comments below and gives them to the LLM,
-- so write a comment wherever a column's meaning is not obvious from its name.

CREATE TABLE categories (
    category_id integer PRIMARY KEY,
    name        text NOT NULL UNIQUE
);

CREATE TABLE products (
    product_id  integer PRIMARY KEY,
    category_id integer NOT NULL REFERENCES categories,
    name        text NOT NULL UNIQUE,
    list_price  numeric(10, 2) NOT NULL CHECK (list_price > 0),
    unit_cost   numeric(10, 2) NOT NULL CHECK (unit_cost > 0)
);

CREATE TABLE customers (
    customer_id integer PRIMARY KEY,
    full_name   text NOT NULL UNIQUE,
    country     text NOT NULL,
    signup_date date NOT NULL
);

CREATE TABLE orders (
    order_id    integer PRIMARY KEY,
    customer_id integer NOT NULL REFERENCES customers,
    order_date  date NOT NULL,
    status      text NOT NULL CHECK (status IN ('completed', 'cancelled', 'refunded'))
);

CREATE TABLE order_items (
    order_id   integer NOT NULL REFERENCES orders,
    product_id integer NOT NULL REFERENCES products,
    quantity   integer NOT NULL CHECK (quantity > 0),
    unit_price numeric(10, 2) NOT NULL CHECK (unit_price > 0),
    discount   numeric(4, 2) NOT NULL DEFAULT 0 CHECK (discount BETWEEN 0 AND 1),
    PRIMARY KEY (order_id, product_id)
);

CREATE INDEX ON orders (customer_id);
CREATE INDEX ON orders (order_date);
CREATE INDEX ON order_items (product_id);

-- Private. The assistant's role gets no access to this table.
CREATE TABLE app_users (
    user_id       integer PRIMARY KEY,
    email         text NOT NULL UNIQUE,
    password_hash text NOT NULL
);

COMMENT ON TABLE categories IS 'Product categories.';
COMMENT ON TABLE products IS 'Products the shop sells.';
COMMENT ON TABLE customers IS 'Registered customers. Some have never placed an order.';
COMMENT ON TABLE orders IS 'One row per order.';
COMMENT ON TABLE order_items IS 'One row per product in an order.';

COMMENT ON COLUMN products.list_price IS
    'Current catalogue price of one unit. Not what was charged: use order_items.unit_price for sales.';
COMMENT ON COLUMN products.unit_cost IS 'What one unit costs the shop. Used for profit.';
COMMENT ON COLUMN customers.country IS 'Full English country name, for example Germany.';
COMMENT ON COLUMN customers.signup_date IS 'Date the customer registered, not the first order date.';
COMMENT ON COLUMN orders.status IS
    'completed, cancelled or refunded. Only completed orders count as sales.';
COMMENT ON COLUMN order_items.unit_price IS
    'Price charged for one unit at the time of the order, before the discount.';
COMMENT ON COLUMN order_items.discount IS
    'Fraction from 0 to 1 taken off the line. 0.10 means 10 percent off.';
