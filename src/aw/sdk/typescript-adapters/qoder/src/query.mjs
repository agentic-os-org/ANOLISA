/** Environment and shutdown shared by the two public Query factories. */
export const hookEnvironment = (environment) => {
  const copy = { ...environment };
  delete copy.QODER_PERSONAL_ACCESS_TOKEN;
  return copy;
};

export function queryIterator(object, close, integration) {
  const iterator = (async function* () {
    try {
      for await (const message of object) yield message;
      if (integration?.failure) throw integration.failure;
    } finally {
      await close();
    }
  })();
  return {
    next: (...args) => iterator.next(...args),
    // IteratorClose shuts down the native transport. Drain outstanding control requests first.
    async return(value) {
      await close();
      return iterator.return(value);
    },
    async throw(error) {
      await close();
      return iterator.throw(error);
    },
    [Symbol.asyncIterator]() {
      return this;
    },
  };
}

export async function closeQueries(pending, instance) {
  try {
    const results = await Promise.allSettled(
      [...pending].map((close) => close()),
    );
    const failure = results.find((result) => result.status === "rejected");
    if (failure) throw failure.reason;
  } finally {
    // Queries with an unconfirmed native stop still own their execution Scope.
    if (!pending.size) await instance.close();
  }
}
