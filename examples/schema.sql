-- A small demo database for the example jobs.
CREATE TABLE users (id INT PRIMARY KEY, name VARCHAR(50), locked TINYINT NOT NULL, lock_reason VARCHAR(20), updated_at DATETIME, photo BLOB);
CREATE TABLE user_settings (id INT AUTO_INCREMENT PRIMARY KEY, user_id INT NOT NULL, name VARCHAR(30) NOT NULL, value VARCHAR(100));
CREATE TABLE orders (id INT PRIMARY KEY, user_id INT NOT NULL, total DECIMAL(10,2));
INSERT INTO users VALUES
  (101, 'Ana', 1, 'import', '2026-01-10 09:00:00', NULL),
  (102, 'Ben; the "#2"', 1, 'import', NULL, NULL),
  (103, 'Cleo', 1, 'fraud', '2026-01-11 09:00:00', NULL),
  (104, 'O''Test \\ user', 0, NULL, '2026-01-12 09:00:00', X'00FF27');
INSERT INTO user_settings (user_id, name, value) VALUES (101, 'export', 'csv'), (104, 'export', 'pdf'), (104, 'color', '#FFF');
INSERT INTO orders VALUES (1, 101, 24.50);
