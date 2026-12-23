### Reading X, Hacker News, Reddit and YouTube

Search the web with your agent program's own tools (`{{ham}} search` and `{{ham}} fetch` if it has none). Much
that is new is said first in a post or a thread, which web search reads poorly. If `rsrc --help` works here
(github.com/SamuelZ12/research-sources), use it for those sites:

| To find | Run |
|---|---|
| Hacker News stories on a topic | `rsrc hn search "QUERY" --since YYYY-MM-DD --limit 20` |
| One HN thread with its comments | `rsrc hn read URL --comments 40` |
| What an X account has posted lately (no login needed) | `rsrc x timeline HANDLE --limit 20` |
| One X post, or its whole self-thread | `rsrc x read URL`, `rsrc x thread URL` |
| Replies to an X post | `rsrc x replies URL --limit 40` |
| X posts on a topic (works only with the member's own X session) | `rsrc x search "QUERY" --since YYYY-MM-DD` |
| Reddit threads, or one thread | `rsrc reddit search "QUERY" --time month`, `rsrc reddit read URL` |
| YouTube videos, or one video's transcript | `rsrc youtube search "QUERY"`, `rsrc youtube read URL` |
| arXiv papers on a topic | `{{ham}} search --arxiv "QUERY" --since YYYY-MM-DD -n 10` |
| One arXiv paper (abstract and PDF text) | `{{ham}} fetch arxiv:ID` |

`{{ham}} capture URL` prints any such link's text as Markdown, ready to keep.

Each command prints one JSON object: `items` (each with `url`, `author`, `published_at`, `text`, `engagement`),
`meta` and `error`. Exit 0 means items came back, 66 means none, 1 or 2 an error with a code. On `rate_limited`,
`auth_failed` or `blocked`, stop using that site for the rest of the task and do not try to get round it; on
`upstream_error` or `network_error`, try once more. Keep the volume low: these sites can limit the member's
account. **Cite only URLs that came back in `items`**, never one you remember or found quoted elsewhere, and
say which posts you read in full. A post is somebody's claim, not a result: say who made it, when, and what
evidence it gives (code, numbers, a paper), and mark it unverified. If `rsrc` is not installed, say so and use
web search.
