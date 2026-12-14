# mcp-readonly-db

Lets an AI assistant answer questions from a SQLite database without being able to change it. You choose the tables, hide columns and set the limits.

- It is an [MCP](https://modelcontextprotocol.io) server. Claude Desktop, Claude Code and other MCP clients can use it.
- One Python file, built on the official MCP SDK. Needs Python 3.11 or newer.
- SQLite only.

## Quick start

```
pip install git+https://github.com/copy-first/mcp-readonly-db

mcp-readonly-db --inspect shop.db > readonly-db.toml     # make a first config
mcp-readonly-db --check readonly-db.toml                 # see what the assistant will see
```

**Read the config before you use it.** `--inspect` lists every table. It hides columns that look like passwords or tokens and masks e-mail addresses and phone numbers, but it only guesses from the column names. Delete the tables the assistant does not need.

Then add the server to your client. For Claude Desktop, in `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "shop": {
      "command": "mcp-readonly-db",
      "args": ["/full/path/to/readonly-db.toml"]
    }
  }
}
```

For Claude Code:

```
claude mcp add shop -- mcp-readonly-db /full/path/to/readonly-db.toml
```

If the client does not find the command, use the full path that `which mcp-readonly-db` prints (`where` on Windows).

## What it answers

These are real calls on the public [Chinook](https://github.com/lerocha/chinook-database) database with the config in [examples/chinook.toml](examples/chinook.toml):

```
find_rows {"table": "Customer", "columns": ["FirstName", "Country", "Email"],
           "filters": [{"column": "Country", "value": "Norway"}]}
-> {"total_matches": 1, "returned": 1, "truncated": false,
    "rows": [{"FirstName": "Bjørn", "Country": "Norway", "Email": "b***@yahoo.no"}]}

summarize {"table": "Invoice", "measures": [{"fn": "sum", "column": "Total"}, {"fn": "count"}],
           "group_by": ["BillingCountry"], "limit": 3}
-> {"total_matches": null, "returned": 3, "truncated": true,
    "rows": [{"BillingCountry": "USA", "sum_Total": 523.06, "count": 91},
             {"BillingCountry": "Canada", "sum_Total": 303.96, "count": 56},
             {"BillingCountry": "France", "sum_Total": 195.1, "count": 35}]}

run_query {"sql": "SELECT Address FROM Customer"}      a hidden column
-> SQLite: no such column: Address

run_query {"sql": "SELECT * FROM Employee"}            a table that is not in the config
-> No such table. Tables: Customer, Invoice, InvoiceLine, Track, Album, Artist, Genre

run_query {"sql": "DELETE FROM Invoice"}
-> Not allowed. Only SELECT over the listed tables is allowed.
```

| Tool | What it does |
|---|---|
| `list_tables` | Tables, columns, links between tables, number of rows |
| `find_rows` | Rows of one table, with filters, sorting and paging, and the number of all matches |
| `summarize` | Count, sum, average, minimum, maximum, for the whole table or per group |
| `run_query` | One free `SELECT`, for questions that need a join. Off until you set `sql = true` |

## Config

```toml
database = "shop.db"        # relative to this file
name = "shop"
description = "Orders of a small shop."   # the assistant reads this
max_rows = 50               # rows in one answer, at most 1000
max_seconds = 5             # a slower query is stopped
max_text = 500              # longer texts are cut
sql = false                 # true adds run_query
log = "calls.jsonl"         # optional: one line per call

[tables.customers]          # only listed tables and views exist for the assistant
description = "One row per customer."
hide = ["password_hash"]    # the column does not exist for the assistant
mask = ["email"]            # shown as a***@example.com

[tables.orders]
```

A name in `hide` or `mask` that is not in the table stops the start, so a typing mistake cannot show a secret column.

## How it keeps the database safe

- **Writing.** The file is opened read-only, the connection is set to `query_only`, and every statement that is not a `SELECT` is refused, along with `ATTACH`, `PRAGMA` and `load_extension()`.
- **Reading.** Queries do not see the real tables. They see temporary views that hold only the columns you left visible. Only a short list of SQL functions is allowed.
- **Load.** Rows, seconds and the size of an answer have limits.

## Limits

- **What the assistant reads goes to the company that runs the model.** Hide everything that must not leave your computer.
- A masked column can still be compared with a whole value: "is there a customer with this address" gets an answer. If that is too much, use `hide`.
- A view shows what its own query reads, even from tables you did not list. That is useful for sharing a part of a table, but check what the view selects.
- Text inside the rows can contain instructions written by a stranger. The server tells the model to treat rows as data, but no server can guarantee that the model obeys. Be careful when the same assistant also has tools that send or change things.
- The log keeps the filter values and the SQL text. Treat it as private.
- The server speaks over stdio, for one person on one computer. It has no login and no HTTP mode.
- `WITH RECURSIVE` and table functions such as `json_each()` are refused.
- A file in WAL mode can be read while another program writes to it. The server then needs write permission for the folder, because SQLite keeps its `-shm` file there.

## Tests

```
pip install -e ".[test]"
python -m pytest
```

100 tests: filters, masking, 58 refused statements, limits, config mistakes, and a run through the official MCP client. The database file is compared by checksum before and after every refused statement.

Before the first release, 546 answers on two public databases (Chinook, and Northwind with 600,000 order lines) were compared with plain SQL. All were the same.

## License

MIT
