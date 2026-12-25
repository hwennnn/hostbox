import { HomeLayout } from 'fumadocs-ui/layouts/home';
import type { ReactNode } from 'react';
import { baseOptions } from '@/lib/layout.shared';
import styles from './home.module.css';

export default function Layout({ children }: { children: ReactNode }) {
  return <HomeLayout {...baseOptions()} className={styles.frame}>{children}</HomeLayout>;
}
