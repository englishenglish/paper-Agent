'use client';

import React, { useEffect } from 'react';
import { GraphViewer } from './GraphViewer';
import { useRagStore } from '@/store/ragStore';

export function GraphRagPage() {
  const { fetchDatabases, databases } = useRagStore();

  useEffect(() => {
    if (databases.length === 0) fetchDatabases();
  }, [databases.length, fetchDatabases]);

  return (
    <div className="w-full h-full">
      <GraphViewer />
    </div>
  );
}
