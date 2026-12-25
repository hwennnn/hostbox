import { ArrowRight, ArrowUpRight, BookOpen, Braces, HardDrive } from 'lucide-react';
import Link from 'next/link';
import { Markdown } from '@/components/markdown';
import { MAP } from '@/lib/docs.ts';
import { renderDoc } from '@/lib/library';
import { basePath, repoUrl } from '@/lib/site.mjs';
import styles from './home.module.css';

const paths = [
  { title: 'Run a machine', href: '/machines/', icon: HardDrive, text: 'Keep files on disk between sessions or start fresh for each task.' },
  { title: 'Use an SDK', href: '/clients/', icon: Braces, text: 'Create a machine and run a command from Python or TypeScript.' },
  { title: 'Systems tutorial', href: '/tutorial/', icon: BookOpen, text: 'Follow a command from the CLI into a container or a microVM.' },
];

export default async function HomePage() {
  const { tree } = await renderDoc(MAP);

  return (
    <div className={styles.home}>
      <section className={styles.hero} aria-labelledby="headline">
        <div className={styles.intro}>
          <p className={styles.eyebrow}>Self-hosted · Open source</p>
          <h1 id="headline">Linux machines<br />for <em>agents.</em></h1>
          <p className={styles.summary}>
            Give each agent a Linux workspace on your own hardware. You set the CPU, memory and disk limits.
          </p>
          <div className={styles.actions}>
            <Link href="/quickstart/">Quickstart <ArrowRight aria-hidden="true" /></Link>
            <a href={repoUrl} rel="noreferrer">View on GitHub <ArrowUpRight aria-hidden="true" /></a>
          </div>
        </div>
        <div className={styles.art}>
          <img src={`${basePath()}/terminal.svg`} width="620" height="510" alt="" />
        </div>
      </section>

      <nav className={styles.paths} aria-label="Explore Hostbox">
        {paths.map(({ title, href, icon: Icon, text }) => (
          <Link key={href} href={href}>
            <Icon className={styles.symbol} aria-hidden="true" />
            <strong>{title} <ArrowUpRight aria-hidden="true" /></strong>
            <span>{text}</span>
          </Link>
        ))}
      </nav>

      <section className={styles.manual} id="manual" aria-labelledby="manual-title">
        <h2 id="manual-title">Hostbox manual</h2>
        <div className="prose">
          <Markdown tree={tree} />
        </div>
      </section>

      <footer className={styles.footer}>
        <span>Experimental software for learning about containers and microVMs.</span>
        <a href={repoUrl} rel="noreferrer">GitHub</a>
        <a href={`${basePath()}/notices.txt`}>Third-party notices</a>
        <Link href="/setup/">Install</Link>
        <Link href="/guide/glossary/">Glossary</Link>
      </footer>
    </div>
  );
}
