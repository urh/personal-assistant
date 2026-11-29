#!/usr/bin/env node
// MCP server for the user's Israeli credit-card scraper.
//
// Spawned on demand by the bot/agent via finance-mcp-launcher.sh, which
// drops privileges to the finance-scraper user and applies the same
// network/process hardening that the old finance-scrape oneshot unit
// used (IPAddressDeny=any, Squid proxy env, ProtectSystem=strict, etc.).
//
// Exposes four tools to the agent:
//   - scrape            run the scraper for one or all providers
//   - list_outputs      list persisted scrape result files
//   - get_output        fetch a specific persisted result
//   - summarize_recent  aggregate transactions across recent runs
//
// Threat model: see finance/README.md.

import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js';
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js';
import { z } from 'zod';

import {
  runScrape,
  listOutputs,
  getOutput,
  summarizeRecent,
  PROVIDER_LABELS,
  DEFAULT_OUTPUT_DIR,
} from './lib.mjs';

const server = new McpServer(
  { name: 'uri-finance', version: '0.1.0' },
  {
    capabilities: { tools: {} },
    instructions:
      "Tools for the user's Israeli credit-card scraper (MAX + Isracard + Amex). " +
      "Each tool call may take 30-90s when it triggers a live scrape; " +
      'list_outputs / get_output / summarize_recent only read previously ' +
      'persisted JSON files and return immediately. Outputs are stored ' +
      `under ${DEFAULT_OUTPUT_DIR}.`,
  },
);

const ProviderEnum = z
  .enum(PROVIDER_LABELS)
  .describe(`One of: ${PROVIDER_LABELS.join(', ')}.`);

server.registerTool(
  'scrape',
  {
    title: 'Scrape credit cards',
    description:
      'Run the Israeli credit-card scraper. Logs into MAX/Isracard/Amex via ' +
      'the locked-down Squid proxy, fetches recent transactions, and writes ' +
      'a timestamped JSON to FINANCE_OUTPUT_DIR. Returns the same JSON. ' +
      'Slow: typically 30-90s per provider.',
    inputSchema: {
      provider: ProviderEnum.optional().describe(
        'Limit to a single provider. Omit to run all three.',
      ),
      monthsBack: z
        .number()
        .int()
        .min(1)
        .max(12)
        .optional()
        .describe('How many months of history to fetch (default 2).'),
      persist: z
        .boolean()
        .optional()
        .describe(
          'Whether to write the result JSON to disk under FINANCE_OUTPUT_DIR. ' +
            'Default true. Set false for ephemeral test runs.',
        ),
    },
  },
  async (args) => {
    const out = await runScrape(args);
    return {
      content: [{ type: 'text', text: JSON.stringify(out, null, 2) }],
    };
  },
);

server.registerTool(
  'list_outputs',
  {
    title: 'List persisted scrape outputs',
    description:
      'List recent scrape result JSON files (newest first). Each entry has ' +
      'filename, sizeBytes, mtime. Use the filename with get_output to ' +
      'fetch the content.',
    inputSchema: {
      limit: z
        .number()
        .int()
        .min(1)
        .max(100)
        .optional()
        .describe('Max files to return (default 20).'),
    },
  },
  async ({ limit }) => {
    const out = await listOutputs(limit ?? 20);
    return { content: [{ type: 'text', text: JSON.stringify(out, null, 2) }] };
  },
);

server.registerTool(
  'get_output',
  {
    title: 'Get one persisted scrape output',
    description:
      'Read a specific scrape JSON by filename, or pass "latest" for the ' +
      'most recent. Returns { filename, path, data }.',
    inputSchema: {
      filename: z
        .string()
        .min(1)
        .describe('A filename from list_outputs, or the literal string "latest".'),
    },
  },
  async ({ filename }) => {
    const out = await getOutput(filename);
    return { content: [{ type: 'text', text: JSON.stringify(out, null, 2) }] };
  },
);

server.registerTool(
  'summarize_recent',
  {
    title: 'Summarize recent transactions',
    description:
      'Aggregate transactions across the most recent persisted run for ' +
      'each provider, restricted to the last N days. Returns per-provider ' +
      'totals (count, sum) and top vendors. Does NOT trigger a fresh ' +
      'scrape; call scrape first if data is stale.',
    inputSchema: {
      days: z
        .number()
        .int()
        .min(1)
        .max(365)
        .optional()
        .describe('Window of recent days (default 30).'),
    },
  },
  async ({ days }) => {
    const out = await summarizeRecent(days ?? 30);
    return { content: [{ type: 'text', text: JSON.stringify(out, null, 2) }] };
  },
);

const transport = new StdioServerTransport();
await server.connect(transport);
