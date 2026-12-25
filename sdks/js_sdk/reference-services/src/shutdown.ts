/** Run `stop`, then exit, on Ctrl+C (SIGINT) or a stop request (SIGTERM). */
export function onShutdown(stop: () => void): void {
  for (const signal of ['SIGINT', 'SIGTERM'] as const) {
    process.once(signal, () => {
      console.log(`\n🛑 Received ${signal}, shutting down...`);
      stop();
      process.exit(0);
    });
  }
}
