export const report: () => string;
export interface ScanResult {
  description: string;
  audioBytes: number;
}
// 0 scan, 1..5 display matrix, 6 restore AAC, 7 verify identical file, 8 measure AAC.
export const mediaTask: (source: number, video: number, dest: number, mode: number) => Promise<ScanResult>;
export const stopMedia: () => void;
export const mediaProgress: () => number;
